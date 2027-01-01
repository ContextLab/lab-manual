"""
Hugging Face service for organization management.

Handles:
- Username validation (public endpoint, no token needed)
- Looking up organization members and the lab's resource groups
- Giving a person access to the organization at one of two levels

There are two resource groups: the shared group (HF_SHARED_GROUP, default
`lab-shared`) and a private group holding Mac backups (HF_BACKUP_GROUP,
default `lab-backups`) that only senior lab members belong to.

Access levels (see ACCESS_LEVELS):
- "senior": organization role `contributor`, `write` in the shared group and
  `write` in the backup group.
- "member": organization role `no_access` plus `read` in the shared group
  (read-only access to shared storage, nothing of their own). A member is
  never added to the backup group; one who is already in it is left there.

Hugging Face has no documented API to add a non-member to an organization
directly. A non-member is invited to the shared resource group by username,
which sends them an email invitation; once they accept they have organization
role `no_access` and the invited role in that one group. A senior therefore
needs a second step after accepting (`finish_senior`) to be raised to
`contributor` and added to the backup group.

If the backup group does not exist, a senior still gets everything else, the
result says what is missing, and the person stays "pending" so `finish_senior`
adds them once the group has been created.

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

# The lab's resource groups, by the key ACCESS_LEVELS uses for them. The
# value is the environment variable that names the group.
SHARED_GROUP = "shared"
BACKUP_GROUP = "backup"
GROUP_ENV_VARS = {SHARED_GROUP: "HF_SHARED_GROUP", BACKUP_GROUP: "HF_BACKUP_GROUP"}

# Access level -> (organization role, {resource group key: role in it}).
# A group a level does not list is neither added nor removed for that level.
ACCESS_LEVELS: dict[str, tuple[str, dict[str, str]]] = {
    "senior": ("contributor", {SHARED_GROUP: "write", BACKUP_GROUP: "write"}),
    "member": ("no_access", {SHARED_GROUP: "read"}),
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
        backup_group: str = "lab-backups",
    ):
        """
        Initialize the Hugging Face service.

        Args:
            token: Fine-grained token scoped to the organization, with "Write
                access to organizations settings / member management" and
                "Write to resource groups"
            org_name: Name of the Hugging Face organization
            shared_group: Name of the lab's shared resource group
            backup_group: Name of the private resource group for Mac backups
                (senior lab members only)
        """
        self.token = token
        self.org_name = org_name
        self.shared_group = shared_group
        self.backup_group = backup_group
        self._group_ids: dict[str, str] = {}  # group name -> id, as found

    @property
    def group_names(self) -> dict[str, str]:
        """Resource group key (see ACCESS_LEVELS) -> the group's name."""
        return {SHARED_GROUP: self.shared_group, BACKUP_GROUP: self.backup_group}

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

    def get_group_id(self, key: str) -> tuple[Optional[str], Optional[str], bool]:
        """
        Look up one of the lab's resource groups by its key (SHARED_GROUP or
        BACKUP_GROUP). IDs are cached after the first success.

        Returns:
            Tuple of (group_id, error_message, missing). `missing` is True
            only when the organization's groups were listed and the group is
            not among them, as opposed to the list not being readable.
        """
        name = self.group_names[key]
        if name in self._group_ids:
            return self._group_ids[name], None, False

        response, error = self._request("GET", f"{self._org_url}/resource-groups")
        if response is None:
            return None, f"Could not list {self.org_name} resource groups: {error}", False
        if response.status_code != 200:
            return None, f"Could not list {self.org_name} resource groups: {_status_error(response)}", False
        try:
            groups = response.json()
        except ValueError:
            return None, f"Could not list {self.org_name} resource groups: response was not JSON", False
        if not isinstance(groups, list):
            return None, f"Could not list {self.org_name} resource groups: unexpected response format", False

        for group in groups:
            if isinstance(group, dict) and group.get("name") and group.get("id"):
                self._group_ids[str(group["name"])] = str(group["id"])

        if name in self._group_ids:
            return self._group_ids[name], None, False

        return None, (
            f"Resource group '{name}' does not exist in the "
            f"{self.org_name} organization. Create it at "
            f"{HF_BASE_URL}/organizations/{self.org_name}/settings/resource-groups "
            f"or set {GROUP_ENV_VARS[key]} to the right name."
        ), True

    def get_shared_group_id(self) -> tuple[Optional[str], Optional[str]]:
        """
        Look up the shared resource group's ID by name.

        Returns:
            Tuple of (group_id, error_message)
        """
        group_id, error, _ = self.get_group_id(SHARED_GROUP)
        return group_id, error

    def get_backup_group_id(self) -> tuple[Optional[str], Optional[str]]:
        """
        Look up the backup resource group's ID by name.

        Returns:
            Tuple of (group_id, error_message)
        """
        group_id, error, _ = self.get_group_id(BACKUP_GROUP)
        return group_id, error

    def _level_targets(
        self, level: str
    ) -> tuple[Optional[dict[str, tuple[str, str]]], Optional[str], Optional[str]]:
        """
        Resolve an access level's resource groups to their IDs.

        Returns:
            Tuple of (targets, error_message, missing_note). `targets` maps
            group ID -> (group name, role wanted) and is None on failure. The
            shared group is required: without it, or when the groups cannot
            be listed, this fails. Any other group the level names that does
            not exist is left out of `targets` and described in
            `missing_note` instead.
        """
        _, group_roles = ACCESS_LEVELS[level]
        targets: dict[str, tuple[str, str]] = {}
        missing: list[str] = []
        # The shared group first, so its absence is the error reported.
        for key in sorted(group_roles, key=lambda k: k != SHARED_GROUP):
            group_id, error, is_missing = self.get_group_id(key)
            if group_id:
                targets[group_id] = (self.group_names[key], group_roles[key])
            elif is_missing and key != SHARED_GROUP:
                missing.append(
                    f"resource group `{self.group_names[key]}` does not exist, so "
                    f"`{group_roles[key]}` access to it was not given: create the group "
                    f"at {HF_BASE_URL}/organizations/{self.org_name}/settings/resource-groups "
                    f"or set {GROUP_ENV_VARS[key]}"
                )
            else:
                return None, error, None
        return targets, None, ("; ".join(missing) or None)

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def _plan_member_update(
        self,
        username: str,
        member: dict,
        org_role: str,
        targets: dict[str, tuple[str, str]],
    ) -> tuple[Optional[dict], Optional[str], Optional[str]]:
        """
        Work out the request that brings an existing member up to (at least)
        the given organization role and the given role in each target group,
        keeping every resource group they are already in. Makes no API call.

        Neither the organization role nor any group role is ever lowered, and
        a group that is not a target is passed through unchanged.

        Args:
            member: The person's entry from the members list
            targets: Group ID -> (group name, role wanted)

        Returns:
            Tuple of (payload, error_message, note). `payload` is the body
            for the role endpoint, or None when there is nothing to change or
            on failure (then `error_message` is set). `note` lists the roles
            that were left alone because they were already higher.
        """
        current_role = member.get("role")
        if current_role not in ORG_ROLE_RANK:
            return None, (
                f"The members list did not give a usable organization role for "
                f"{username} (got {current_role!r}); the token may lack member "
                f"management access. Nothing was changed."
            ), None

        # Sending an empty or partial resourceGroups list removes the member
        # from every group left out, so refuse to proceed unless the member's
        # current groups are known in full.
        existing_groups = member.get("resourceGroups")
        if not isinstance(existing_groups, list):
            return None, (
                f"The members list did not include {username}'s resource groups; "
                f"the token may lack member management access. Nothing was changed."
            ), None

        groups: list[dict] = []
        current: dict[str, str] = {}  # target group ID -> the member's role in it
        for group in existing_groups:
            if not isinstance(group, dict) or not group.get("id") or not group.get("role"):
                return None, (
                    f"Could not read one of {username}'s existing resource groups "
                    f"({str(group)[:80]}). Nothing was changed."
                ), None
            if str(group["id"]) in targets:
                current[str(group["id"])] = str(group["role"])
            else:
                groups.append({"id": str(group["id"]), "role": str(group["role"])})

        notes = []

        new_org_role = org_role
        if ORG_ROLE_RANK[current_role] > ORG_ROLE_RANK[org_role]:
            new_org_role = current_role
            notes.append(f"organization role left at `{current_role}`")
        changed = new_org_role != current_role

        for group_id, (group_name, group_role) in targets.items():
            new_group_role = group_role
            have = current.get(group_id)
            if have is not None and (
                have not in GROUP_ROLE_RANK
                or GROUP_ROLE_RANK[have] > GROUP_ROLE_RANK[group_role]
            ):
                new_group_role = have
                notes.append(f"role in {group_name} left at `{have}`")
            changed = changed or new_group_role != have
            groups.append({"id": group_id, "role": new_group_role})

        note = "; ".join(notes) if notes else None
        if not changed:
            return None, None, note
        return {"role": new_org_role, "resourceGroups": groups}, None, note

    def _set_member(
        self,
        username: str,
        member: dict,
        org_role: str,
        targets: dict[str, tuple[str, str]],
    ) -> tuple[bool, Optional[str]]:
        """
        Bring an existing member up to (at least) the given organization role
        and target group roles (see `_plan_member_update`).

        Returns (success, message): on success the message is None, or a note
        about a role that was left alone.
        """
        payload, error, note = self._plan_member_update(username, member, org_role, targets)
        if error:
            return False, error
        if payload is None:
            logger.info(f"{username} already has the requested Hugging Face access")
            return True, note

        response, error = self._request(
            "PUT",
            f"{self._org_url}/members/{username}/role",
            json=payload,
        )
        if response is None:
            return False, error
        if response.status_code not in (200, 204):
            return False, _status_error(response)

        group_summary = ", ".join(f"{role} in {name}" for name, role in targets.values())
        logger.info(
            f"Set {username} to {payload['role']} in {self.org_name} "
            f"(at least {group_summary})"
        )
        return True, note

    def grant_access(self, username: str, level: str) -> tuple[bool, Optional[str], str]:
        """
        Give a person access to the organization at the given level.

        An existing member is set to the level's roles (never lowered; see
        `_plan_member_update`). A non-member is sent an email invitation to
        the shared resource group, the only group an invitation can name; a
        "senior" invited this way still needs `finish_senior` once they have
        accepted.

        Args:
            username: Hugging Face username
            level: "senior" or "member" (see ACCESS_LEVELS)

        Returns:
            Tuple of (success, message, state). State is "invited" (email
            invitation sent to a non-member), "already_invited" (a pending
            invitation or membership already exists), "updated" (existing
            member set to the target), "incomplete" (existing member set to
            everything except a group of this level that does not exist, so
            `finish_senior` is still needed; the message says which), or ""
            on failure. On success the message is None or a note, e.g. that a
            higher existing role was left alone.
        """
        try:
            if level not in ACCESS_LEVELS:
                return False, f"Unknown access level '{level}'", ""
            if not is_valid_username_format(username):
                return False, f"'{username}' is not a valid Hugging Face username", ""

            org_role, group_roles = ACCESS_LEVELS[level]

            targets, error, missing_note = self._level_targets(level)
            if targets is None:
                return False, error, ""

            member, error = self._find_member(username)
            if error:
                return False, error, ""

            if member is not None:
                success, message = self._set_member(username, member, org_role, targets)
                if not success:
                    return False, message, ""
                notes = "; ".join(n for n in (message, missing_note) if n) or None
                return True, notes, "incomplete" if missing_note else "updated"

            group_id, error = self.get_shared_group_id()
            if not group_id:
                return False, error, ""
            invite_role = group_roles[SHARED_GROUP]
            response, error = self._request(
                "POST",
                f"{self._org_url}/resource-groups/{group_id}/invite",
                json={"username": username, "role": invite_role},
            )
            if response is None:
                return False, error, ""
            if response.status_code in (200, 201, 204):
                logger.info(f"Invited {username} to {self.org_name}/{self.shared_group} as {invite_role}")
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
        Bring a person who has accepted their invitation up to the senior
        level: organization role `contributor` and the senior role in every
        senior resource group, the backup group included.

        The group memberships are checked even when the person is already
        `contributor` or higher. Nothing is ever lowered.

        Args:
            username: Hugging Face username

        Returns:
            Tuple of (success, error_message). `(False, "not a member yet")`
            if they have not accepted the invitation. If a senior group does
            not exist, everything else is still done and the result is
            `(False, <which group is missing>)`, so the caller keeps the
            person pending and a later call finishes the job once the group
            has been created.
        """
        try:
            if not is_valid_username_format(username):
                return False, f"'{username}' is not a valid Hugging Face username"

            org_role, _ = ACCESS_LEVELS["senior"]

            member, error = self._find_member(username)
            if error:
                return False, error
            if member is None:
                return False, "not a member yet"

            targets, error, missing_note = self._level_targets("senior")
            if targets is None:
                return False, error

            success, message = self._set_member(username, member, org_role, targets)
            if not success:
                return False, message
            if missing_note:
                return False, missing_note
            return True, None

        except Exception as e:  # never raise out of a public method
            logger.exception(f"Unexpected error finishing Hugging Face access for {username}")
            return False, f"Unexpected error: {e}"
