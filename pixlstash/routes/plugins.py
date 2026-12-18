"""Settings > Plugins: list the published plugin catalogue and install from it.

``GET /plugins/catalogue`` lists what ``pixlstash-cli plugins available``
lists: the plugins published in the plugins repository at ``main``. ``POST
/plugins/install`` installs one of them by name, in the background, and ``GET
/plugins/install`` reports how that install is going. The work itself is in
:mod:`pixlstash.services.plugin_install_service`.

Authorization is declared in ``pixlstash/authz/registry.py``. Installing runs
pip and writes code the server process will import, so both install routes
carry the §16.3 locality tier; the catalogue is owner-only, like the plugin
lists beside it.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from pixlstash import plugin_install
from pixlstash.auth import is_local_or_tailscale_ip
from pixlstash.services import plugin_install_service


class CatalogueEntry(BaseModel):
    """One published plugin."""

    kind: str = Field(description="`captioning` or `image`.")
    name: str
    display_name: str
    summary: str = ""
    author: str = ""
    license: str = ""
    installed: bool = False
    problem: Optional[str] = Field(
        default=None,
        description="Why the repository's copy could not be read; not installable.",
    )


class CatalogueResponse(BaseModel):
    """Body of ``GET /plugins/catalogue``."""

    plugins: list[CatalogueEntry]
    can_install: bool = Field(
        description=(
            "Whether this caller may install: the same locality test the "
            "install route's gate applies."
        )
    )
    in_docker: bool = Field(
        description=(
            "The server runs in a container, where packages a plugin adds do "
            "not outlive the container."
        )
    )


class PluginInstallRequest(BaseModel):
    """Body of ``POST /plugins/install``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        pattern=r"^[a-z][a-z0-9_]*$",
        max_length=100,
        description="A plugin name from the catalogue. Nothing else is accepted.",
    )
    skip_packages: bool = Field(
        default=False,
        description="Install the plugin without the packages it asks for.",
    )
    accept: list[str] = Field(
        default_factory=list,
        max_length=500,
        description=(
            "The `key` of every flagged change the last `needs_confirmation` "
            "answer listed, to agree to them."
        ),
    )


class PackageChange(BaseModel):
    """One package pip would install."""

    name: str
    version: str
    installed: Optional[str] = None
    moves: bool
    url: Optional[str] = None
    flagged: bool
    key: str


class PluginInstallStatus(BaseModel):
    """The current or last install."""

    model_config = ConfigDict(extra="allow")

    status: str = Field(
        description="`idle`, `running`, `needs_confirmation`, `done` or `failed`."
    )
    name: Optional[str] = None
    display_name: Optional[str] = None
    kind: Optional[str] = None
    step: Optional[str] = Field(
        default=None,
        description=(
            "While running: `fetching`, `resolving`, `installing_plugin` or "
            "`installing_packages`."
        ),
    )
    message: Optional[str] = None
    changes: list[PackageChange] = []
    options: list[str] = Field(
        default=[],
        description="Option lines the plugin's requirements pass to pip.",
    )
    warnings: list[str] = []
    packages_skipped: bool = False
    plugin_installed: bool = Field(
        default=False,
        description=(
            "The plugin's files are in place. True on a `failed` install whose "
            "packages could not be installed."
        ),
    )
    restart_required: bool = False
    pending_restart: list[str] = Field(
        default=[],
        description="Plugins installed since start-up that load after a restart.",
    )


def create_router(server) -> APIRouter:
    """Create the plugin catalogue router.

    Args:
        server: The Server instance, for ``auth``.

    Returns:
        The configured router.
    """
    router = APIRouter()

    def _caller_is_local(request: Request) -> bool:
        # The predicate the gate applies to LOCAL_OWNER_ONLY, so the pane's
        # buttons and what the install route allows cannot disagree.
        if is_local_or_tailscale_ip(server.auth.real_client_ip(request)):
            return True
        return bool(server.auth.allow_remote_host_ops)

    @router.get(
        "/plugins/catalogue",
        summary="List the published plugins",
        description=(
            "Every captioning plugin and image filter published in the "
            "PixlStash-plugins repository at main, read without importing "
            "any of it, and whether each is installed here. 502 when the "
            "repository cannot be downloaded."
        ),
        tags=["plugins"],
        response_model=CatalogueResponse,
    )
    def get_catalogue(request: Request):
        try:
            entries = plugin_install.catalogue()
        except plugin_install.PluginError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return CatalogueResponse(
            plugins=[CatalogueEntry(**vars(entry)) for entry in entries],
            can_install=_caller_is_local(request),
            in_docker=server.running_in_docker(),
        )

    @router.post(
        "/plugins/install",
        summary="Install a published plugin",
        description=(
            "Starts installing one plugin from the catalogue, by name, in the "
            "background, and answers the status at once; poll GET "
            "/plugins/install. Stops at `needs_confirmation`, with nothing "
            "written, when its packages would replace one already installed "
            "or come from outside PyPI; send the listed keys back in `accept` "
            "to go ahead. 409 while another install runs. Runs pip on this "
            "computer, so the local owner only."
        ),
        tags=["plugins"],
        response_model=PluginInstallStatus,
    )
    def install_plugin(request: Request, payload: PluginInstallRequest = Body(...)):
        server.auth.ensure_secure_when_required(request)
        try:
            return plugin_install_service.start(
                payload.name,
                skip_packages=payload.skip_packages,
                accept=payload.accept,
            )
        except plugin_install_service.InstallBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get(
        "/plugins/install",
        summary="How the plugin install is going",
        description="The current or last plugin install, and what waits for a restart.",
        tags=["plugins"],
        response_model=PluginInstallStatus,
    )
    def plugin_install_status(request: Request):
        return plugin_install_service.status()

    return router
