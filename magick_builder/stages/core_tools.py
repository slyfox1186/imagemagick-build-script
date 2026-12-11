"""m4, libtool and pkg-config: the tools every later configure run uses."""

from __future__ import annotations

from pathlib import Path

from ..registry import GNU_FALLBACK_MIRROR, GNU_PRIMARY_MIRROR
from ..runtime.context import BuildContext
from .helpers import configure_make_install
from .system_setup import (
    FORTIFY_FLAGS,
    HOST_PKG_CONFIG,
    LINK_HARDENING_FLAGS,
    release_info,
    system_pkg_config_dirs,
)


def libtool_version(distribution: str, version: str) -> str:
    return release_info(distribution, version).libtool


def gnu_download(context: BuildContext, path: str) -> Path:
    return context.download_with_fallback(
        f"{GNU_PRIMARY_MIRROR}/{path}", f"{GNU_FALLBACK_MIRROR}/{path}"
    )


def install_core_tools(context: BuildContext) -> None:
    context.logger.banner("Building Core Tools")
    workspace = context.workspace

    resolved = context.resolve("m4")
    if resolved and context.build("m4", resolved.version):
        source = gnu_download(context, f"m4/m4-{resolved.version}.tar.xz")
        configure_make_install(context, source, library=False)
        context.build_done("m4", resolved.version)

    version = libtool_version(context.operating_system, context.release_version)
    if context.build("libtool", version):
        source = gnu_download(context, f"libtool/libtool-{version}.tar.xz")
        # The workspace m4 when it was built, otherwise the APT copy. libltdl
        # follows the link mode: ImageMagick needs it for OpenCL and modules.
        m4 = workspace / "bin/m4" if context.package_enabled("m4") else "m4"
        configure_make_install(context, source, f"M4={m4}")
        context.build_done("libtool", version)

    resolved = context.resolve("pkg-config")
    if resolved and context.build("pkg-config", resolved.version):
        source = context.download(
            f"https://pkgconfig.freedesktop.org/releases/pkg-config-{resolved.version}.tar.gz"
        )
        # Bootstrap with the distribution GLib even when a previous workspace
        # contains its own resolver, headers, libraries or .pc files.
        multiarch = context.multiarch
        configure_make_install(
            context,
            source,
            f"PKG_CONFIG={HOST_PKG_CONFIG}",
            "PKG_CONFIG_PATH=",
            f"PKG_CONFIG_LIBDIR={system_pkg_config_dirs(multiarch)}",
            f"--with-pc-path={context.workspace_pkg_config_path}",
            f"--with-system-include-path=/usr/include/{multiarch}:/usr/include",
            f"--with-system-library-path=/usr/lib/{multiarch}:/usr/lib:/lib/{multiarch}:/lib",
            f"CPPFLAGS={FORTIFY_FLAGS}",
            f"LDFLAGS={LINK_HARDENING_FLAGS}",
            library=False,
        )
        context.build_done("pkg-config", resolved.version)
