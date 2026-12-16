"""The operator-configured workspace is a ceiling for every requested scope."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nanobot.security.workspace_access import (
    WORKSPACE_SCOPE_METADATA_KEY,
    WorkspaceScopeCeilingError,
    WorkspaceScopeResolver,
    validate_workspace_scope_payload,
)
from nanobot.webui.workspaces import WebUIWorkspaceController


def _layout(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path / "data"
    workspace = base / "ws"
    paths = {
        "workspace": workspace,
        "inner": workspace / "inner",
        "sibling": base / "ws-other",
        "outside": tmp_path / "elsewhere",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    escape = workspace / "escape"
    try:
        escape.symlink_to(paths["outside"], target_is_directory=True)
        (workspace / "alias").symlink_to(paths["inner"], target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")
    return paths


def _requested(paths: dict[str, Path], case: str) -> str:
    workspace = paths["workspace"]
    return {
        "outside": str(paths["outside"]),
        # data/ws/inner/../../../elsewhere: lexically under the workspace.
        "dotdot": f"{workspace}/inner/../../../{paths['outside'].name}",
        "prefix_sibling": str(paths["sibling"]),
        "symlink_escape": str(workspace / "escape"),
        "symlink_escape_child": str(workspace / "inner" / ".." / "escape"),
    }[case]


_ESCAPES = ["outside", "dotdot", "prefix_sibling", "symlink_escape", "symlink_escape_child"]


@pytest.mark.parametrize("case", _ESCAPES)
def test_validation_rejects_paths_outside_the_ceiling(tmp_path: Path, case: str) -> None:
    paths = _layout(tmp_path)
    requested = _requested(paths, case)
    assert Path(requested).resolve().is_dir()
    with pytest.raises(WorkspaceScopeCeilingError, match="inside the configured workspace"):
        validate_workspace_scope_payload(
            {"project_path": requested, "access_mode": "restricted"},
            default_workspace=paths["workspace"],
            default_restrict_to_workspace=True,
        )


@pytest.mark.parametrize("case", _ESCAPES)
@pytest.mark.parametrize("where", ["message", "session"])
def test_turn_boundary_clamps_paths_outside_the_ceiling(
    tmp_path: Path, case: str, where: str,
) -> None:
    paths = _layout(tmp_path)
    raw = {
        WORKSPACE_SCOPE_METADATA_KEY: {
            "project_path": _requested(paths, case),
            "access_mode": "restricted",
        },
    }
    resolver = WorkspaceScopeResolver(paths["workspace"], default_restrict_to_workspace=True)

    scope = resolver.for_turn(
        channel="websocket",
        message_metadata=raw if where == "message" else {},
        session_metadata=raw if where == "session" else None,
    )

    assert scope.metadata() == resolver.default().metadata()
    assert scope.project_path == paths["workspace"].resolve()
    assert scope.restrict_to_workspace is True


@pytest.mark.parametrize("requested", ["workspace", "inner", "alias"])
def test_paths_inside_the_ceiling_are_kept(tmp_path: Path, requested: str) -> None:
    paths = _layout(tmp_path)
    target = paths["workspace"] / "alias" if requested == "alias" else paths[requested]
    resolver = WorkspaceScopeResolver(paths["workspace"], default_restrict_to_workspace=True)

    scope = resolver.for_turn(
        channel="websocket",
        message_metadata={
            WORKSPACE_SCOPE_METADATA_KEY: {"project_path": str(target), "access_mode": "restricted"},
        },
        session_metadata=None,
    )

    assert scope.project_path == target.resolve()
    assert scope.access_mode == "restricted"


@pytest.mark.parametrize("project", ["workspace", "inner"])
def test_full_access_is_above_a_restricted_ceiling(tmp_path: Path, project: str) -> None:
    paths = _layout(tmp_path)
    with pytest.raises(WorkspaceScopeCeilingError, match="full workspace access is disabled"):
        validate_workspace_scope_payload(
            {"project_path": str(paths[project]), "access_mode": "full"},
            default_workspace=paths["workspace"],
            default_restrict_to_workspace=True,
        )


def test_unrestricted_operator_has_no_tighter_ceiling(tmp_path: Path) -> None:
    paths = _layout(tmp_path)
    scope = validate_workspace_scope_payload(
        {"project_path": str(paths["outside"]), "access_mode": "full"},
        default_workspace=paths["workspace"],
        default_restrict_to_workspace=False,
    )
    assert scope.project_path == paths["outside"].resolve()
    assert scope.access_mode == "full"


@pytest.mark.parametrize("case", ["outside", "full"])
def test_out_of_ceiling_message_scope_is_never_persisted(tmp_path: Path, case: str) -> None:
    paths = _layout(tmp_path)
    resolver = WorkspaceScopeResolver(paths["workspace"], default_restrict_to_workspace=True)
    stale = {"project_path": str(paths["outside"]), "access_mode": "full"}
    session = SimpleNamespace(metadata={WORKSPACE_SCOPE_METADATA_KEY: stale})
    requested = (
        {"project_path": str(paths["outside"]), "access_mode": "restricted"}
        if case == "outside"
        else {"project_path": str(paths["workspace"]), "access_mode": "full"}
    )
    msg = SimpleNamespace(channel="websocket", metadata={WORKSPACE_SCOPE_METADATA_KEY: requested})

    resolver.persist_message_scope(session, msg)

    assert WORKSPACE_SCOPE_METADATA_KEY not in session.metadata


def test_in_ceiling_message_scope_is_persisted(tmp_path: Path) -> None:
    paths = _layout(tmp_path)
    resolver = WorkspaceScopeResolver(paths["workspace"], default_restrict_to_workspace=True)
    session = SimpleNamespace(metadata={})
    requested = {"project_path": str(paths["inner"]), "access_mode": "restricted"}

    resolver.persist_message_scope(
        session, SimpleNamespace(channel="websocket", metadata={WORKSPACE_SCOPE_METADATA_KEY: requested}),
    )

    assert session.metadata[WORKSPACE_SCOPE_METADATA_KEY] == requested


@pytest.mark.parametrize("case", _ESCAPES)
def test_owner_webui_selection_cannot_exceed_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    monkeypatch.setattr("nanobot.webui.workspaces.get_webui_dir", lambda: tmp_path / "webui")
    paths = _layout(tmp_path)
    controller = WebUIWorkspaceController(
        session_manager=None,
        default_workspace=paths["workspace"],
        default_restrict_to_workspace=True,
    )
    with pytest.raises(WorkspaceScopeCeilingError):
        controller.scope_for_new_chat(
            {WORKSPACE_SCOPE_METADATA_KEY: {
                "project_path": _requested(paths, case), "access_mode": "restricted",
            }},
            can_change_project=True,
            can_use_full_access=True,
        )


def _unresolved(paths: dict[str, Path], textual: str):
    """A scope whose project_path is exactly ``textual``, not pre-resolved.

    Every current caller builds scopes with ``build_workspace_scope``, which
    resolves the path. The ceiling must not depend on that: it resolves the
    project itself, so a future caller that skips resolution stays safe.
    """
    import dataclasses

    from nanobot.security.workspace_access import build_workspace_scope

    scope = build_workspace_scope(paths["inner"], "restricted")
    return dataclasses.replace(scope, project_path=Path(textual))


@pytest.mark.parametrize("case", ["symlink_escape", "dotdot", "symlink_escape_child"])
def test_ceiling_resolves_an_unresolved_project_path(tmp_path: Path, case: str) -> None:
    from nanobot.security.workspace_access import (
        enforce_workspace_scope_ceiling,
        workspace_scope_within_ceiling,
    )

    paths = _layout(tmp_path)
    textual = _requested(paths, case)
    # Textually under the workspace, but it resolves outside it.
    assert textual.startswith(str(paths["workspace"]) + "/")
    assert not Path(textual).resolve().is_relative_to(paths["workspace"].resolve())
    scope = _unresolved(paths, textual)

    with pytest.raises(WorkspaceScopeCeilingError, match="inside the configured workspace"):
        enforce_workspace_scope_ceiling(
            scope, default_workspace=paths["workspace"], default_restrict_to_workspace=True,
        )
    assert not workspace_scope_within_ceiling(
        scope, default_workspace=paths["workspace"], default_restrict_to_workspace=True,
    )


@pytest.mark.parametrize("textual", ["alias", "inner/../alias"])
def test_ceiling_accepts_an_unresolved_symlink_that_stays_inside(tmp_path: Path, textual: str) -> None:
    from nanobot.security.workspace_access import enforce_workspace_scope_ceiling

    paths = _layout(tmp_path)
    scope = _unresolved(paths, f"{paths['workspace']}/{textual}")

    assert enforce_workspace_scope_ceiling(
        scope, default_workspace=paths["workspace"], default_restrict_to_workspace=True,
    ) is scope
