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
    _run_huggingface_step,
    build_hf_access_block,
    finish_pending_seniors,
)
from cdl_bot.handlers.workflow_listener import _parse_workflow_message
from cdl_bot.models.onboarding_request import OnboardingRequest
from cdl_bot.services.huggingface_service import (
    ACCESS_LEVELS,
    GROUP_ROLE_RANK,
    ORG_ROLE_RANK,
    SENIOR_ROLES,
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
            "senior": ("contributor", "write"),
            "member": ("no_access", "read"),
        }

    def test_roles_are_rankable(self):
        for org_role, group_role in ACCESS_LEVELS.values():
            assert org_role in ORG_ROLE_RANK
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
