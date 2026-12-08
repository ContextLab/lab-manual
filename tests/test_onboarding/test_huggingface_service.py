"""
Tests for the HuggingFaceService.

IMPORTANT: These tests make REAL Hugging Face API calls.

Tests are designed to be safe:
- Username validation only queries the public user overview endpoint
- Member and resource group listing only read organization data
- grant_access / finish_senior are only called for a username that does not
  exist, so no invitation is sent and no real person's role is changed

Tests that need the organization token (HF_ORG_TOKEN) skip when it is unset.
"""

import os
from pathlib import Path
import sys

import pytest

# Ensure scripts package is importable
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cdl_bot.handlers.approval import (
    _get_selected_hf_access,
    _record_hf_grant,
    _run_huggingface_step,
    build_hf_access_block,
    finish_pending_seniors,
)
from cdl_bot.handlers.workflow_listener import _parse_workflow_message
from cdl_bot.models.onboarding_request import OnboardingRequest
from cdl_bot.services.huggingface_service import (
    ACCESS_LEVELS,
    BACKUP_GROUP,
    GROUP_ENV_VARS,
    GROUP_ROLE_RANK,
    ORG_ROLE_RANK,
    SENIOR_ROLES,
    SHARED_GROUP,
    HuggingFaceService,
    default_access_level,
    is_valid_username_format,
    normalize_username,
    validate_username,
)
from cdl_bot.storage import RequestStorage

# A username that is well-formed but does not exist on Hugging Face
NONEXISTENT_USER = "this-user-definitely-does-not-exist-12345678"


class TestNormalizeUsername:
    """Tests for the shared username normalization helper (no network)."""

    def test_bare_username_unchanged(self):
        assert normalize_username("julien-c") == "julien-c"

    def test_whitespace_stripped(self):
        assert normalize_username("  julien-c \n") == "julien-c"

    def test_leading_at_removed(self):
        assert normalize_username("@julien-c") == "julien-c"

    def test_full_profile_url(self):
        assert normalize_username("https://huggingface.co/julien-c") == "julien-c"

    def test_profile_url_variants(self):
        assert normalize_username("http://www.huggingface.co/julien-c/") == "julien-c"
        assert normalize_username("huggingface.co/julien-c") == "julien-c"
        assert normalize_username("hf.co/julien-c") == "julien-c"
        assert normalize_username("https://huggingface.co/julien-c?tab=models") == "julien-c"
        assert normalize_username("https://huggingface.co/julien-c/some-model") == "julien-c"

    def test_slack_link_markup(self):
        assert normalize_username("<https://huggingface.co/julien-c>") == "julien-c"
        assert normalize_username("<https://huggingface.co/julien-c|huggingface.co/julien-c>") == "julien-c"

    def test_empty_input(self):
        assert normalize_username("") == ""
        assert normalize_username("   ") == ""
        assert normalize_username(None) == ""

    def test_non_profile_url_gives_nothing(self):
        assert normalize_username("https://huggingface.co/join") == ""
        assert normalize_username("https://huggingface.co/settings/tokens") == ""


class TestUsernameFormat:
    """Tests for the username pattern (no network)."""

    def test_valid_formats(self):
        for username in ["julien-c", "a", "User_1.name", "0abc", "a" * 96]:
            assert is_valid_username_format(username), username

    def test_invalid_formats(self):
        for username in [
            "", "-leading-dash", ".leading-dot", "has space", "has/slash",
            "../members", "name?x=1", "name#frag", "a" * 97, "naïve", "a\nb",
        ]:
            assert not is_valid_username_format(username), repr(username)

    def test_validate_rejects_bad_format_without_network(self):
        """A malformed username is rejected before any request is made."""
        is_valid, error = validate_username("../organizations/contextlab")
        assert is_valid is False
        assert "not a valid" in error

    def test_service_rejects_bad_format_without_network(self):
        """Bad usernames and levels never reach the API, so no token is needed."""
        service = HuggingFaceService("not-a-real-token")

        assert service.grant_access("has/slash", "senior") == (
            False, "'has/slash' is not a valid Hugging Face username", "",
        )
        ok, error, state = service.grant_access("julien-c", "owner")
        assert ok is False and state == ""
        assert "Unknown access level" in error

        ok, error = service.finish_senior("has space")
        assert ok is False
        assert "not a valid" in error

        assert service.get_member("has/slash") is None

    def test_token_only_sent_to_hugging_face(self):
        """The authenticated helper refuses any other host, without a request."""
        service = HuggingFaceService("not-a-real-token")
        response, error = service._request("GET", "https://example.com/api/organizations/x/members")
        assert response is None
        assert "refusing" in error


class TestAccessLevels:
    """Tests for the level mapping constants (no network)."""

    def test_level_mapping(self):
        assert ACCESS_LEVELS == {
            "senior": ("contributor", {"shared": "write", "backup": "write"}),
            "member": ("no_access", {"shared": "read"}),
        }

    def test_only_seniors_get_the_backup_group(self):
        assert ACCESS_LEVELS["senior"][1][BACKUP_GROUP] == "write"
        assert BACKUP_GROUP not in ACCESS_LEVELS["member"][1]
        # Every level is in the shared group: an invitation goes through it.
        for _, group_roles in ACCESS_LEVELS.values():
            assert SHARED_GROUP in group_roles

    def test_each_group_has_its_environment_variable(self):
        assert GROUP_ENV_VARS == {"shared": "HF_SHARED_GROUP", "backup": "HF_BACKUP_GROUP"}

    def test_roles_are_rankable(self):
        for org_role, group_roles in ACCESS_LEVELS.values():
            assert org_role in ORG_ROLE_RANK
            for key, group_role in group_roles.items():
                assert key in GROUP_ENV_VARS
                assert group_role in GROUP_ROLE_RANK
        assert ORG_ROLE_RANK["no_access"] < ORG_ROLE_RANK["read"] < ORG_ROLE_RANK["contributor"]
        assert ORG_ROLE_RANK["contributor"] < ORG_ROLE_RANK["write"] < ORG_ROLE_RANK["admin"]
        assert GROUP_ROLE_RANK["read"] < GROUP_ROLE_RANK["contributor"] < GROUP_ROLE_RANK["write"]
        assert GROUP_ROLE_RANK["write"] < GROUP_ROLE_RANK["admin"]

    def test_senior_roles(self):
        assert set(SENIOR_ROLES) == {
            "Graduate Student",
            "Postdoctoral Researcher",
            "Lab Manager",
            "Research Scientist",
        }

    def test_default_access_level(self):
        for role in SENIOR_ROLES:
            assert default_access_level(role) == "senior"
        assert default_access_level("Undergraduate") == "member"
        # Workflow-initiated requests have no role: least privilege
        assert default_access_level("") == "member"

    def test_service_defaults(self):
        service = HuggingFaceService("not-a-real-token")
        assert service.org_name == "contextlab"
        assert service.shared_group == "lab-shared"
        assert service.backup_group == "lab-backups"
        assert service.group_names == {"shared": "lab-shared", "backup": "lab-backups"}

    def test_config_reads_the_backup_group(self, monkeypatch):
        from cdl_bot.config import HuggingFaceConfig

        monkeypatch.setenv("HF_ORG_TOKEN", "not-a-real-token")
        monkeypatch.delenv("HF_SHARED_GROUP", raising=False)
        monkeypatch.delenv("HF_BACKUP_GROUP", raising=False)
        config = HuggingFaceConfig.from_env()
        assert config.shared_group == "lab-shared"
        assert config.backup_group == "lab-backups"

        monkeypatch.setenv("HF_BACKUP_GROUP", "mac-backups")
        assert HuggingFaceConfig.from_env().backup_group == "mac-backups"


# Group IDs as the API gives them: opaque strings.
SHARED_ID = "66aaaaaaaaaaaaaaaaaaaaaa"
BACKUP_ID = "66bbbbbbbbbbbbbbbbbbbbbb"
OTHER_ID = "66cccccccccccccccccccccc"

SENIOR_TARGETS = {SHARED_ID: ("lab-shared", "write"), BACKUP_ID: ("lab-backups", "write")}
MEMBER_TARGETS = {SHARED_ID: ("lab-shared", "read")}


def _groups(payload: dict) -> dict:
    return {g["id"]: g["role"] for g in payload["resourceGroups"]}


class TestPlanMemberUpdate:
    """
    The request worked out for an existing member (no network: the plan is
    computed from a members-list entry and nothing is sent).
    """

    service = HuggingFaceService("not-a-real-token")

    def _plan(self, member, level, targets):
        org_role, _ = ACCESS_LEVELS[level]
        return self.service._plan_member_update("someone", member, org_role, targets)

    def test_senior_gets_contributor_and_both_groups(self):
        member = {"user": "someone", "role": "no_access",
                  "resourceGroups": [{"id": SHARED_ID, "role": "write"}]}
        payload, error, note = self._plan(member, "senior", SENIOR_TARGETS)
        assert error is None and note is None
        assert payload["role"] == "contributor"
        assert _groups(payload) == {SHARED_ID: "write", BACKUP_ID: "write"}

    def test_contributor_missing_only_the_backup_group_is_still_updated(self):
        """finish_senior used to stop at 'already contributor'."""
        member = {"user": "someone", "role": "contributor",
                  "resourceGroups": [{"id": SHARED_ID, "role": "write"}]}
        payload, error, note = self._plan(member, "senior", SENIOR_TARGETS)
        assert error is None and note is None
        assert payload == {"role": "contributor", "resourceGroups": [
            {"id": SHARED_ID, "role": "write"}, {"id": BACKUP_ID, "role": "write"},
        ]}

    def test_senior_with_everything_in_place_changes_nothing(self):
        member = {"user": "someone", "role": "contributor", "resourceGroups": [
            {"id": SHARED_ID, "role": "write"}, {"id": BACKUP_ID, "role": "write"},
        ]}
        assert self._plan(member, "senior", SENIOR_TARGETS) == (None, None, None)
        # ... so the service reports success without sending anything
        assert self.service._set_member("someone", member, "contributor", SENIOR_TARGETS) == (True, None)

    def test_member_is_not_added_to_the_backup_group(self):
        member = {"user": "someone", "role": "no_access", "resourceGroups": []}
        payload, error, note = self._plan(member, "member", MEMBER_TARGETS)
        assert error is None and note is None
        assert payload == {"role": "no_access",
                           "resourceGroups": [{"id": SHARED_ID, "role": "read"}]}

    def test_member_already_in_the_backup_group_is_left_in_it(self):
        member = {"user": "someone", "role": "no_access", "resourceGroups": [
            {"id": BACKUP_ID, "role": "write"}, {"id": OTHER_ID, "role": "admin"},
        ]}
        payload, error, _ = self._plan(member, "member", MEMBER_TARGETS)
        assert error is None
        assert _groups(payload) == {BACKUP_ID: "write", OTHER_ID: "admin", SHARED_ID: "read"}

    def test_member_level_with_nothing_to_change_keeps_backup_membership(self):
        member = {"user": "someone", "role": "no_access", "resourceGroups": [
            {"id": SHARED_ID, "role": "read"}, {"id": BACKUP_ID, "role": "write"},
        ]}
        assert self._plan(member, "member", MEMBER_TARGETS) == (None, None, None)

    def test_no_role_is_ever_lowered(self):
        member = {"user": "someone", "role": "admin", "resourceGroups": [
            {"id": SHARED_ID, "role": "admin"}, {"id": BACKUP_ID, "role": "admin"},
        ]}
        payload, error, note = self._plan(member, "senior", SENIOR_TARGETS)
        assert payload is None and error is None
        assert "organization role left at `admin`" in note
        assert "role in lab-shared left at `admin`" in note
        assert "role in lab-backups left at `admin`" in note

        payload, error, note = self._plan(member, "member", MEMBER_TARGETS)
        assert payload is None and error is None
        assert "lab-backups" not in note

    def test_a_lower_backup_role_is_raised_for_a_senior(self):
        member = {"user": "someone", "role": "contributor", "resourceGroups": [
            {"id": SHARED_ID, "role": "write"}, {"id": BACKUP_ID, "role": "read"},
        ]}
        payload, _, _ = self._plan(member, "senior", SENIOR_TARGETS)
        assert _groups(payload) == {SHARED_ID: "write", BACKUP_ID: "write"}

    def test_senior_without_the_backup_group_keeps_other_groups(self):
        """What is planned when the backup group does not exist."""
        targets = {SHARED_ID: ("lab-shared", "write")}
        member = {"user": "someone", "role": "no_access",
                  "resourceGroups": [{"id": OTHER_ID, "role": "read"}]}
        payload, error, _ = self._plan(member, "senior", targets)
        assert error is None
        assert payload["role"] == "contributor"
        assert _groups(payload) == {OTHER_ID: "read", SHARED_ID: "write"}

    def test_unreadable_member_entries_change_nothing(self):
        for member in [
            {"user": "someone", "resourceGroups": []},
            {"user": "someone", "role": "contributor"},
            {"user": "someone", "role": "contributor", "resourceGroups": [{"id": SHARED_ID}]},
        ]:
            payload, error, _ = self._plan(member, "senior", SENIOR_TARGETS)
            assert payload is None
            assert "Nothing was changed" in error
            ok, message = self.service._set_member("someone", member, "contributor", SENIOR_TARGETS)
            assert ok is False and "Nothing was changed" in message


class TestRecordGrant:
    """How a grant_access result is recorded on the request (no network)."""

    def _record(self, level, state, message=None):
        request = _make_request(huggingface_username="julien-c", hf_access=level)
        line = _record_hf_grant(request, "julien-c", level, state, message, "contextlab")
        return request, line

    def test_invited_senior_is_pending(self):
        for state in ["invited", "already_invited"]:
            request, line = self._record("senior", state)
            assert request.hf_invitation_sent is True
            assert request.hf_senior_pending is True
            assert request.hf_pending_username == "julien-c"
            assert "backups group" in line

    def test_invited_member_is_not_pending(self):
        request, line = self._record("member", "invited")
        assert request.hf_invitation_sent is True
        assert request.hf_senior_pending is False
        assert request.hf_pending_username == ""
        assert "backups" not in line

    def test_updated_clears_pending(self):
        request, line = self._record("senior", "updated", "organization role left at `admin`")
        assert request.hf_senior_pending is False
        assert request.hf_pending_username == ""
        assert line.startswith(":white_check_mark:")
        assert "organization role left at `admin`" in line

    def test_missing_backup_group_keeps_a_senior_pending(self):
        """Everything else was done; the note is a result, not a failure."""
        note = "resource group `lab-backups` does not exist, so `write` access to it was not given"
        request, line = self._record("senior", "incomplete", note)
        assert request.hf_senior_pending is True
        assert request.hf_pending_username == "julien-c"
        assert request.hf_invitation_sent is False
        assert line.startswith(":warning:")
        assert note in line
        assert "once the group exists" in line

class TestUsernameValidationLive:
    """Username validation against the live public endpoint (no token)."""

    def test_validate_existing_username(self):
        is_valid, error = validate_username("julien-c")
        assert is_valid is True
        assert error is None

    def test_validate_nonexistent_username(self):
        is_valid, error = validate_username(NONEXISTENT_USER)
        assert is_valid is False
        assert error is not None
        assert "not found" in error.lower()

    def test_service_method_uses_public_check(self):
        """The method needs no valid token: the public endpoint is unauthenticated."""
        service = HuggingFaceService("not-a-real-token")
        assert service.validate_username("julien-c") == (True, None)


def _make_request(**kwargs) -> OnboardingRequest:
    return OnboardingRequest(
        slack_user_id="U12345678",
        slack_channel_id="D87654321",
        name="Test User",
        **kwargs,
    )


class TestApprovalSelector:
    """Tests for the approval message selector and reading it back (no network)."""

    def test_no_block_without_username(self):
        assert build_hf_access_block(_make_request(role="Graduate Student")) is None

    def test_block_options_and_default_senior(self):
        block = build_hf_access_block(
            _make_request(huggingface_username="julien-c", role="Postdoctoral Researcher")
        )
        accessory = block["accessory"]
        assert accessory["type"] == "radio_buttons"
        assert [o["value"] for o in accessory["options"]] == ["senior", "member", "skip"]
        assert accessory["initial_option"]["value"] == "senior"
        assert "julien-c" in block["text"]["text"]

    def test_default_member_for_undergrad_and_no_role(self):
        for role in ["Undergraduate", ""]:
            block = build_hf_access_block(_make_request(huggingface_username="julien-c", role=role))
            assert block["accessory"]["initial_option"]["value"] == "member"

    def test_block_fits_slack_limits(self):
        block = build_hf_access_block(_make_request(huggingface_username="a" * 96, role=""))
        for option in block["accessory"]["options"]:
            assert len(option["text"]["text"]) <= 75
            assert len(option["description"]["text"]) <= 75

    def test_read_selection_from_state(self):
        request = _make_request(huggingface_username="julien-c", role="Undergraduate")
        block = build_hf_access_block(request)
        action_id = block["accessory"]["action_id"]
        for value in ["senior", "member", "skip"]:
            body = {"state": {"values": {block["block_id"]: {
                action_id: {"type": "radio_buttons", "selected_option": {"value": value}},
            }}}}
            assert _get_selected_hf_access(body, request) == value

    def test_selection_falls_back_to_role_default(self):
        senior = _make_request(huggingface_username="julien-c", role="Lab Manager")
        undergrad = _make_request(huggingface_username="julien-c", role="Undergraduate")
        assert _get_selected_hf_access({}, senior) == "senior"
        assert _get_selected_hf_access({"state": {"values": {}}}, undergrad) == "member"
        # A radio group with nothing selected comes back as selected_option: None
        body = {"state": {"values": {"hf_access_block": {"hf_access_select": {"selected_option": None}}}}}
        assert _get_selected_hf_access(body, undergrad) == "member"

    def test_no_selection_without_username(self):
        body = {"state": {"values": {"hf_access_block": {
            "hf_access_select": {"selected_option": {"value": "senior"}},
        }}}}
        assert _get_selected_hf_access(body, _make_request(role="Lab Manager")) == ""


class TestApprovalStepWithoutService:
    """The approval step's branches that make no Hugging Face call."""

    def test_no_username_is_a_note_not_an_issue(self):
        results, errors = [], []
        _run_huggingface_step(_make_request(), None, results, errors)
        assert errors == []
        assert len(results) == 1 and "no username given" in results[0]

    def test_skip_selected(self):
        request = _make_request(huggingface_username="julien-c", hf_access="skip")
        results, errors = [], []
        _run_huggingface_step(request, None, results, errors)
        assert errors == []
        assert len(results) == 1 and "skipped" in results[0]
        assert request.hf_invitation_sent is False

    def test_not_configured_is_reported(self):
        request = _make_request(huggingface_username="julien-c", hf_access="member")
        results, errors = [], []
        _run_huggingface_step(request, None, results, errors)
        assert results == []
        assert errors == [":warning: Hugging Face not configured; add `julien-c` by hand"]
        assert request.hf_invitation_sent is False
        assert request.hf_senior_pending is False


class TestFinishPendingSeniorsStorage:
    """finish_pending_seniors with real file storage, on paths that make no API call."""

    def test_no_service_changes_nothing(self, temp_dir):
        storage = RequestStorage(temp_dir / "requests.json")
        storage.save(_make_request(
            huggingface_username=NONEXISTENT_USER, hf_access="senior", hf_senior_pending=True,
        ))

        assert finish_pending_seniors(storage, None) == []

        reloaded = RequestStorage(temp_dir / "requests.json")
        assert reloaded.get("U12345678").hf_senior_pending is True

    def test_nothing_pending_makes_no_calls(self, temp_dir):
        storage = RequestStorage(temp_dir / "requests.json")
        storage.save(_make_request(huggingface_username="julien-c", hf_access="member"))
        # With nothing flagged the service is never used, so a bad token is harmless
        assert finish_pending_seniors(storage, HuggingFaceService("not-a-real-token")) == []

    def test_flag_without_an_invited_username_upgrades_nobody(self, temp_dir):
        """A resubmitted form can change huggingface_username. The upgrade must
        never follow it: with no invited username on record the flag is cleared
        and no account is touched (no API call is made, so a bad token is harmless)."""
        storage = RequestStorage(temp_dir / "requests.json")
        storage.save(_make_request(
            huggingface_username="julien-c", hf_access="senior",
            hf_senior_pending=True, hf_pending_username="",
        ))

        assert finish_pending_seniors(storage, HuggingFaceService("not-a-real-token")) == []

        reloaded = RequestStorage(temp_dir / "requests.json").get("U12345678")
        assert reloaded.hf_senior_pending is False
        assert reloaded.huggingface_username == "julien-c"

    def test_upgrade_targets_the_invited_username_not_the_submitted_one(self, temp_dir):
        """The invited name does not exist, the submitted one does. A real call
        with a token that cannot list members fails either way, and the record
        keeps the invited name as the only upgrade target."""
        storage = RequestStorage(temp_dir / "requests.json")
        storage.save(_make_request(
            huggingface_username="julien-c", hf_access="senior",
            hf_senior_pending=True, hf_pending_username=NONEXISTENT_USER,
        ))

        assert finish_pending_seniors(storage, HuggingFaceService("not-a-real-token")) == []

        reloaded = RequestStorage(temp_dir / "requests.json").get("U12345678")
        assert reloaded.hf_senior_pending is True
        assert reloaded.hf_pending_username == NONEXISTENT_USER


class TestWorkflowMessageParsing:
    """The DM parser's Hugging Face line (also used by the startup replay)."""

    HEADER = "CDL Onboarding submission from <@U12345678|someone>\n\n"

    def _parse(self, body: str) -> dict:
        return _parse_workflow_message(self.HEADER + body)

    def test_label_and_value_on_one_line(self):
        assert self._parse("Hugging Face username: julien-c")["huggingface_username"] == "julien-c"
        assert self._parse("HuggingFace: @julien-c")["huggingface_username"] == "julien-c"
        parsed = self._parse("huggingface username: https://huggingface.co/julien-c")
        assert parsed["huggingface_username"] == "julien-c"

    def test_answer_on_following_line(self):
        parsed = self._parse(
            "What's your GitHub username?\noctocat\n\n"
            "What's your Hugging Face username?\njulien-c\n\n"
            "What's your GMail address (include @gmail.com or @dartmouth.edu)?\nsomeone@gmail.com"
        )
        assert parsed["huggingface_username"] == "julien-c"
        assert parsed["github_username"] == "octocat"
        assert parsed["email"] == "someone@gmail.com"

    def test_answer_after_answer_to_line(self):
        parsed = self._parse(
            "What's your Hugging Face username?\n"
            "Answer to: What's your Hugging Face username?\n"
            "julien-c"
        )
        assert parsed["huggingface_username"] == "julien-c"

    def test_profile_url_answer(self):
        parsed = self._parse(
            "What's your Hugging Face username?\n"
            "<https://huggingface.co/julien-c|huggingface.co/julien-c>"
        )
        assert parsed["huggingface_username"] == "julien-c"
        parsed = self._parse("My page is https://huggingface.co/julien-c thanks")
        assert parsed["huggingface_username"] == "julien-c"

    def test_unanswered_question(self):
        parsed = self._parse(
            "What's your Hugging Face username?\n\n"
            "What's your GMail address (include @gmail.com or @dartmouth.edu)?\nsomeone@gmail.com"
        )
        assert "huggingface_username" not in parsed
        assert "huggingface_username" not in self._parse("What's your Hugging Face username?\nnone")

    def test_url_answer_line_is_not_read_as_a_question(self):
        """A bare profile URL is the answer; the line after it is not."""
        parsed = self._parse("https://huggingface.co/julien-c\nSomeone")
        assert parsed["huggingface_username"] == "julien-c"

    def test_message_without_hugging_face(self):
        parsed = self._parse("What's your GitHub username?\noctocat")
        assert "huggingface_username" not in parsed
        assert parsed["github_username"] == "octocat"


class TestOrganizationRead:
    """Read-only organization calls. Require HF_ORG_TOKEN."""

    def test_list_members(self, hf_service):
        members, error = hf_service.list_members()
        assert error is None
        assert isinstance(members, list)
        assert len(members) > 0
        for member in members:
            assert member.get("user")
        # A member-management token sees roles and resource groups
        assert all(m.get("role") in ORG_ROLE_RANK for m in members)
        assert all(isinstance(m.get("resourceGroups"), list) for m in members)

    def test_get_member_found_and_not_found(self, hf_service):
        members, _ = hf_service.list_members()
        first = members[0]["user"]
        assert hf_service.get_member(first)["user"] == first
        assert hf_service.get_member(first.upper())["user"] == first
        assert hf_service.get_member(NONEXISTENT_USER) is None

    def test_find_shared_group(self, hf_service):
        group_id, error = hf_service.get_shared_group_id()
        assert error is None
        assert group_id
        # Cached on the second call
        assert hf_service.get_shared_group_id() == (group_id, None)

    def test_missing_backup_group_is_a_note_not_a_failure(self, hf_org_token):
        """Read-only: resolves the senior level against a backup group that
        does not exist. The shared group is still found."""
        service = HuggingFaceService(
            hf_org_token,
            os.environ.get("HF_ORG_NAME", "contextlab"),
            os.environ.get("HF_SHARED_GROUP", "lab-shared"),
            "no-such-group-12345678",
        )
        group_id, error, missing = service.get_group_id(BACKUP_GROUP)
        assert group_id is None and missing is True
        assert "no-such-group-12345678" in error and "HF_BACKUP_GROUP" in error
        assert service.get_backup_group_id() == (None, error)

        shared_id, _ = service.get_shared_group_id()
        targets, error, note = service._level_targets("senior")
        assert error is None
        assert targets == {shared_id: (service.shared_group, "write")}
        assert "no-such-group-12345678" in note and "HF_BACKUP_GROUP" in note

        # The member level does not involve the backup group at all
        assert service._level_targets("member") == (
            {shared_id: (service.shared_group, "read")}, None, None,
        )

    def test_missing_shared_group_fails_every_level(self, hf_org_token):
        service = HuggingFaceService(
            hf_org_token, os.environ.get("HF_ORG_NAME", "contextlab"), "no-such-group-12345678",
        )
        for level in ["senior", "member"]:
            targets, error, note = service._level_targets(level)
            assert targets is None and note is None
            assert "HF_SHARED_GROUP" in error

    def test_missing_shared_group_is_a_clear_error(self, hf_org_token):
        service = HuggingFaceService(hf_org_token, os.environ.get("HF_ORG_NAME", "contextlab"), "no-such-group-12345678")
        group_id, error = service.get_shared_group_id()
        assert group_id is None
        assert "no-such-group-12345678" in error
        assert "does not exist" in error


class TestOrganizationWriteRefusals:
    """
    Write paths, exercised only for a username that does not exist, so nothing
    is invited or changed. Require HF_ORG_TOKEN.
    """

    def test_grant_access_nonexistent_user(self, hf_service):
        for level in ["member", "senior"]:
            ok, error, state = hf_service.grant_access(NONEXISTENT_USER, level)
            assert ok is False
            assert error
            assert state == ""

    def test_finish_senior_nonexistent_user(self, hf_service):
        ok, error = hf_service.finish_senior(NONEXISTENT_USER)
        assert ok is False
        assert error == "not a member yet"
