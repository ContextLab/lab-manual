"""
Hugging Face service for organization management.

Handles:
- Username validation (public endpoint, no token needed)
- Looking up organization members and the shared resource group
- Giving a person access to the organization at one of two levels

Access levels:
- "senior": organization role `contributor` plus `write` in the shared
  resource group.
- "member": organization role `no_access` plus `read` in the shared resource
  group (read-only access to shared storage, nothing of their own).

Hugging Face has no documented API to add a non-member to an organization
directly. A non-member is invited to the shared resource group by username,
which sends them an email invitation; once they accept they have organization
role `no_access` and the invited role in the group. A senior therefore needs a
second step after accepting (`finish_senior`) to be raised to `contributor`.

No public method raises: failures come back as `(False, message)`.
"""

import logging
import re
from typing import Optional

import requests

logger = logging.getLogger(__name__)

HF_BASE_URL = "https://huggingface.co"
REQUEST_TIMEOUT = 30  # seconds

# Usernames are checked against this before being placed in a URL.
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")

# Access level -> (organization role, role in the shared resource group)
ACCESS_LEVELS: dict[str, tuple[str, str]] = {
    "senior": ("contributor", "write"),
    "member": ("no_access", "read"),
}

# Onboarding roles that default to the "senior" level. Everyone else
# (including requests with no role at all) defaults to "member".
SENIOR_ROLES = (
    "Graduate Student",
    "Postdoctoral Researcher",
    "Lab Manager",
    "Research Scientist",
)

# Roles from lowest to highest, for "never lower an existing role" checks.
ORG_ROLE_RANK = {"no_access": 0, "read": 1, "contributor": 2, "write": 3, "admin": 4}
GROUP_ROLE_RANK = {"read": 0, "contributor": 1, "write": 2, "admin": 3}

# First path segments of huggingface.co URLs that are not user profiles.
_NON_USER_PATHS = {
    "join", "login", "settings", "organizations", "docs", "models", "datasets",
    "spaces", "blog", "pricing", "tasks", "learn", "papers", "posts", "new",
    "api", "chat", "collections", "enterprise",
}

_PROFILE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:huggingface\.co|hf\.co)/+([^/?#\s|>]+)",
    re.IGNORECASE,
)


def normalize_username(text: Optional[str]) -> str:
    """
    Reduce what a person typed to a bare Hugging Face username.

    Accepts a bare username, one with a leading `@`, or a profile URL
    (`https://huggingface.co/name`, `huggingface.co/name/`, or Slack's
    `<https://huggingface.co/name|huggingface.co/name>` link markup).

    Returns the text otherwise unchanged (stripped), so the caller can still
    show the person what they entered; use `is_valid_username_format` or
    `validate_username` to check it. Returns "" for empty input and for
    Hugging Face URLs that are not a profile (e.g. huggingface.co/join).
    """
    if not text:
        return ""
    value = text.strip()

    # Slack link markup: <url|label> or <url>
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].split("|")[0].strip()

    url_match = _PROFILE_URL_RE.search(value)
    if url_match:
        value = url_match.group(1)
        if value.lower() in _NON_USER_PATHS:
            return ""

    return value.strip().lstrip("@").strip().strip("/")


def is_valid_username_format(username: str) -> bool:
    """Check a username against the allowed pattern, without any network call."""
    return bool(username) and USERNAME_RE.match(username) is not None


def default_access_level(role: str) -> str:
    """The access level preselected for a new member with the given lab role."""
    return "senior" if role in SENIOR_ROLES else "member"


def _short_body(response: requests.Response) -> str:
    """A short, single-line excerpt of a response body for error messages."""
    try:
        body = response.text or ""
    except Exception:
        body = ""
    return " ".join(body.split())[:200]


def _status_error(response: requests.Response) -> str:
    """Format an unexpected response as '<status> <short body>'."""
    return f"{response.status_code} {_short_body(response)}".strip()


def validate_username(username: str) -> tuple[bool, Optional[str]]:
    """
    Check that a Hugging Face user exists.

    Uses the public, unauthenticated user overview endpoint, so it works
    whether or not the bot has an organization token.

    Args:
        username: Bare Hugging Face username (see `normalize_username`)

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not is_valid_username_format(username):
        error_msg = f"'{username}' is not a valid Hugging Face username"
        logger.warning(error_msg)
        return False, error_msg

    try:
        response = requests.get(
            f"{HF_BASE_URL}/api/users/{username}/overview",
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        error_msg = f"Error validating Hugging Face user '{username}': {e}"
        logger.error(error_msg)
        return False, error_msg

    if response.status_code == 200:
        logger.info(f"Validated Hugging Face username: {username}")
        return True, None
    if response.status_code == 404:
        error_msg = f"Hugging Face user '{username}' not found"
        logger.warning(error_msg)
        return False, error_msg

    error_msg = f"Error validating Hugging Face user '{username}': {_status_error(response)}"
    logger.error(error_msg)
    return False, error_msg


class HuggingFaceService:
    """Service for Hugging Face organization operations."""

    def __init__(
        self,
        token: str,
        org_name: str = "contextlab",
        shared_group: str = "lab-shared",
    ):
        """
        Initialize the Hugging Face service.

        Args:
            token: Fine-grained token scoped to the organization, with "Write
                access to organizations settings / member management" and
                "Write to resource groups"
            org_name: Name of the Hugging Face organization
            shared_group: Name of the lab's shared resource group
        """
        self.token = token
        self.org_name = org_name
        self.shared_group = shared_group
        self._shared_group_id: Optional[str] = None

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    @property
    def _org_url(self) -> str:
        return f"{HF_BASE_URL}/api/organizations/{self.org_name}"

    def _request(
        self,
        method: str,
        url: str,
        **kwargs,
    ) -> tuple[Optional[requests.Response], Optional[str]]:
        """Send an authenticated request. Returns (response, error_message)."""
        # The token is only ever sent to huggingface.co, including when
        # following a pagination link taken from a response header.
        if not url.startswith(f"{HF_BASE_URL}/"):
            return None, f"refusing to send the token to {url[:80]}"
        try:
            response = requests.request(
                method,
                url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=REQUEST_TIMEOUT,
                **kwargs,
            )
            return response, None
        except requests.RequestException as e:
            return None, f"request failed: {e}"

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def validate_username(self, username: str) -> tuple[bool, Optional[str]]:
        """
        Check that a Hugging Face user exists (public endpoint, no token sent).

        Returns:
            Tuple of (is_valid, error_message)
        """
        return validate_username(username)

    def list_members(self) -> tuple[Optional[list[dict]], Optional[str]]:
        """
        List the organization's members.

        With a member-management token each entry carries `user`, `role` and
        `resourceGroups`.

        Returns:
            Tuple of (members, error_message); members is None on failure
        """
        members: list[dict] = []
        url: Optional[str] = f"{self._org_url}/members"
        params: Optional[dict] = {"limit": 500, "includeExternal": "true"}

        # Follow `Link: <...>; rel="next"` cursors, with a cap as a backstop.
        for _ in range(100):
            if not url:
                break
            response, error = self._request("GET", url, params=params)
            if response is None:
                return None, f"Could not list {self.org_name} members: {error}"
            if response.status_code != 200:
                return None, f"Could not list {self.org_name} members: {_status_error(response)}"
            try:
                page = response.json()
            except ValueError:
                return None, f"Could not list {self.org_name} members: response was not JSON"
            if not isinstance(page, list):
                return None, f"Could not list {self.org_name} members: unexpected response format"
            members.extend(m for m in page if isinstance(m, dict))

            url = response.links.get("next", {}).get("url")
            params = None  # the next link already carries the query string

        return members, None

    def _find_member(self, username: str) -> tuple[Optional[dict], Optional[str]]:
        """Find a member by username. Returns (member or None, error_message)."""
        members, error = self.list_members()
        if members is None:
            return None, error
        wanted = username.lower()
        for member in members:
            if str(member.get("user", "")).lower() == wanted:
                return member, None
        return None, None

    def get_member(self, username: str) -> Optional[dict]:
        """
        Get a member of the organization by username.

        Args:
            username: Hugging Face username

        Returns:
            The member's entry from the members list, or None if the person
            is not a member (or the list could not be read; that is logged)
        """
        if not is_valid_username_format(username):
            return None
        member, error = self._find_member(username)
        if error:
            logger.error(error)
        return member

    def get_shared_group_id(self) -> tuple[Optional[str], Optional[str]]:
        """
        Look up the shared resource group's ID by name (cached after the
        first success).

        Returns:
            Tuple of (group_id, error_message)
        """
        if self._shared_group_id:
            return self._shared_group_id, None

        response, error = self._request("GET", f"{self._org_url}/resource-groups")
        if response is None:
            return None, f"Could not list {self.org_name} resource groups: {error}"
        if response.status_code != 200:
            return None, f"Could not list {self.org_name} resource groups: {_status_error(response)}"
        try:
            groups = response.json()
        except ValueError:
            return None, f"Could not list {self.org_name} resource groups: response was not JSON"
        if not isinstance(groups, list):
            return None, f"Could not list {self.org_name} resource groups: unexpected response format"

        for group in groups:
            if isinstance(group, dict) and group.get("name") == self.shared_group and group.get("id"):
                self._shared_group_id = str(group["id"])
                return self._shared_group_id, None

        return None, (
            f"Resource group '{self.shared_group}' does not exist in the "
            f"{self.org_name} organization. Create it at "
            f"{HF_BASE_URL}/organizations/{self.org_name}/settings/resource-groups "
            f"or set HF_SHARED_GROUP to the right name."
        )

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def _set_member(
        self,
        username: str,
        member: dict,
        org_role: str,
        group_role: str,
        group_id: str,
    ) -> tuple[bool, Optional[str]]:
        """
        Bring an existing member up to (at least) the given organization role
        and shared-group role, keeping every resource group they are already in.

        Neither role is ever lowered. Returns (success, message): on success
        the message is None, or a note about a role that was left alone.
        """
        current_role = member.get("role")
        if current_role not in ORG_ROLE_RANK:
            return False, (
                f"The members list did not give a usable organization role for "
                f"{username} (got {current_role!r}); the token may lack member "
                f"management access. Nothing was changed."
            )

        # Sending an empty or partial resourceGroups list removes the member
        # from every group left out, so refuse to proceed unless the member's
        # current groups are known in full.
        existing_groups = member.get("resourceGroups")
        if not isinstance(existing_groups, list):
            return False, (
                f"The members list did not include {username}'s resource groups; "
                f"the token may lack member management access. Nothing was changed."
            )

        groups: list[dict] = []
        shared_current: Optional[str] = None
        for group in existing_groups:
            if not isinstance(group, dict) or not group.get("id") or not group.get("role"):
                return False, (
                    f"Could not read one of {username}'s existing resource groups "
                    f"({str(group)[:80]}). Nothing was changed."
                )
            if str(group["id"]) == group_id:
                shared_current = str(group["role"])
            else:
                groups.append({"id": str(group["id"]), "role": str(group["role"])})

        notes = []

        new_org_role = org_role
        if ORG_ROLE_RANK[current_role] > ORG_ROLE_RANK[org_role]:
            new_org_role = current_role
            notes.append(f"organization role left at `{current_role}`")

        new_group_role = group_role
        if shared_current is not None and (
            shared_current not in GROUP_ROLE_RANK
            or GROUP_ROLE_RANK[shared_current] > GROUP_ROLE_RANK[group_role]
        ):
            new_group_role = shared_current
            notes.append(f"role in {self.shared_group} left at `{shared_current}`")
        groups.append({"id": group_id, "role": new_group_role})

        note = "; ".join(notes) if notes else None

        if new_org_role == current_role and new_group_role == shared_current:
            logger.info(f"{username} already has the requested Hugging Face access")
            return True, note

        response, error = self._request(
            "PUT",
            f"{self._org_url}/members/{username}/role",
            json={"role": new_org_role, "resourceGroups": groups},
        )
        if response is None:
            return False, error
        if response.status_code not in (200, 204):
            return False, _status_error(response)

        logger.info(
            f"Set {username} to {new_org_role} in {self.org_name} "
            f"({new_group_role} in {self.shared_group})"
        )
        return True, note

    def grant_access(self, username: str, level: str) -> tuple[bool, Optional[str], str]:
        """
        Give a person access to the organization at the given level.

        An existing member is set to the level's roles (never lowered; see
        `_set_member`). A non-member is sent an email invitation to the shared
        resource group; a "senior" invited this way still needs
        `finish_senior` once they have accepted.

        Args:
            username: Hugging Face username
            level: "senior" or "member" (see ACCESS_LEVELS)

        Returns:
            Tuple of (success, message, state). State is "invited" (email
            invitation sent to a non-member), "already_invited" (a pending
            invitation or membership already exists), "updated" (existing
            member set to the target), or "" on failure. On success the
            message is None or a note, e.g. that a higher existing role was
            left alone.
        """
        try:
            if level not in ACCESS_LEVELS:
                return False, f"Unknown access level '{level}'", ""
            if not is_valid_username_format(username):
                return False, f"'{username}' is not a valid Hugging Face username", ""

            org_role, group_role = ACCESS_LEVELS[level]

            group_id, error = self.get_shared_group_id()
            if not group_id:
                return False, error, ""

            member, error = self._find_member(username)
            if error:
                return False, error, ""

            if member is not None:
                success, message = self._set_member(username, member, org_role, group_role, group_id)
                return success, message, "updated" if success else ""

            response, error = self._request(
                "POST",
                f"{self._org_url}/resource-groups/{group_id}/invite",
                json={"username": username, "role": group_role},
            )
            if response is None:
                return False, error, ""
            if response.status_code in (200, 201, 204):
                logger.info(f"Invited {username} to {self.org_name}/{self.shared_group} as {group_role}")
                return True, None, "invited"
            if response.status_code == 409:
                logger.info(f"{username} already has an invitation to {self.org_name}")
                return True, None, "already_invited"
            return False, _status_error(response), ""

        except Exception as e:  # never raise out of a public method
            logger.exception(f"Unexpected error granting Hugging Face access to {username}")
            return False, f"Unexpected error: {e}", ""

    def finish_senior(self, username: str) -> tuple[bool, Optional[str]]:
        """
        Raise a person who has accepted their invitation to the senior level.

        No-op success if they are already `contributor` or higher.

        Args:
            username: Hugging Face username

        Returns:
            Tuple of (success, error_message). `(False, "not a member yet")`
            if they have not accepted the invitation.
        """
        try:
            if not is_valid_username_format(username):
                return False, f"'{username}' is not a valid Hugging Face username"

            org_role, group_role = ACCESS_LEVELS["senior"]

            member, error = self._find_member(username)
            if error:
                return False, error
            if member is None:
                return False, "not a member yet"

            current_role = member.get("role")
            if ORG_ROLE_RANK.get(current_role, -1) >= ORG_ROLE_RANK[org_role]:
                return True, None

            group_id, error = self.get_shared_group_id()
            if not group_id:
                return False, error

            success, message = self._set_member(username, member, org_role, group_role, group_id)
            return success, (None if success else message)

        except Exception as e:  # never raise out of a public method
            logger.exception(f"Unexpected error finishing Hugging Face access for {username}")
            return False, f"Unexpected error: {e}"
