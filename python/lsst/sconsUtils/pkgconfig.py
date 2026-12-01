# This file is part of sconsUtils.
#
# Developed for the LSST Data Management System.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""pkg-config support for sconsUtils.

This module knows how to construct the ``PKG_CONFIG_PATH`` search path
sconsUtils uses for every pkg-config invocation, and how to run a
pkg-config implementation, preferably ``pkgconf``, itself.  It is
deliberately free of any SCons import so that it can be unit tested with
plain ``pytest`` and reused outside of an SCons build.
"""

from __future__ import annotations

__all__ = (
    "GENERATED_SHIM_SUBDIR",
    "MODULE_PREFIX",
    "TEMPLATE_SUFFIX",
    "VERSION_TOKEN",
    "CyclicDependencyError",
    "PkgConfig",
    "PkgConfigDependencies",
    "PkgConfigError",
    "ResolvedDependencies",
    "SyntheticConfiguration",
    "apply_to_env",
    "build_search_path",
    "cfg_path",
    "check_single_format",
    "find_executable",
    "main",
    "module_name",
    "output_path",
    "remove_generated_pc",
    "resolve",
    "static_shim_dir",
    "synthesize_cfg_module",
    "template_path",
    "write_pc_from_template",
    "write_shims",
)

import argparse
import dataclasses
import glob
import os
import re
import shlex
import shutil
import subprocess
import sys
import types
from collections.abc import Mapping, Sequence
from typing import Any

#: Prefix applied to an EUPS product name to get its pkg-config module name.
MODULE_PREFIX = "lsst_"

#: Suffix of a pkg-config template file, relative to a package's build root.
TEMPLATE_SUFFIX = ".pc.in"

#: Token substituted with the real version string in a template file.
VERSION_TOKEN = "@VERSION@"

#: Subdirectory, relative to a build root, holding configure-time shims.
GENERATED_SHIM_SUBDIR = os.path.join(".sconf_temp", "pkgconfig")

#: Names of the pkg-config implementations looked for on ``PATH``, in order
#: of preference within a directory.  conda-forge provides ``pkgconf``, and
#: not every build of it also installs a ``pkg-config`` link.
_EXECUTABLE_NAMES = ("pkgconf", "pkg-config")

# Matches the same `<name>_DIR` / `<name>_DIR_EXTRA` environment variables
# that `state.py` scans when building the EUPS configuration search path.
_DIR_VAR_RE = re.compile(r"^(?P<name>\w+)_DIR(?P<extra>_EXTRA)?$")

#: Compiler and linker options whose argument is a separate token, such as
#: ``-framework Accelerate``.  This is the list SCons's ``ParseFlags`` keeps
#: together, plus the linker options pkg-config files are known to use.
_OPTIONS_WITH_ARGUMENT = frozenset(
    {
        "--param",
        "-D",
        "-U",
        "-Xlinker",
        "-Xpreprocessor",
        "-arch",
        "-framework",
        "-idirafter",
        "-imacros",
        "-include",
        "-iquote",
        "-isysroot",
        "-isystem",
        "-rpath",
        "-weak_framework",
    }
)


class PkgConfigError(RuntimeError):
    """Raised when invoking pkg-config fails or is misconfigured."""


class CyclicDependencyError(PkgConfigError):
    """Raised when `PkgConfig.closure` finds a cycle in ``Requires``.

    The exception message lists the modules on the cycle, in path order,
    e.g. ``"a -> b -> a"``.
    """


def module_name(package_name: str) -> str:
    """Return the pkg-config module name for an EUPS package.

    Parameters
    ----------
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Returns
    -------
    name : `str`
        The pkg-config module name, e.g. ``"lsst_afw"``.
    """
    return MODULE_PREFIX + package_name


def template_path(build_root: str, package_name: str) -> str:
    """Return the path of a package's pkg-config template file.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Returns
    -------
    path : `str`
        The path of the template, e.g. ``"<build_root>/lsst_afw.pc.in"``.
    """
    return os.path.join(build_root, module_name(package_name) + TEMPLATE_SUFFIX)


def cfg_path(build_root: str, package_name: str) -> str:
    """Return the path of a package's legacy ``ups/<name>.cfg`` file.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Returns
    -------
    path : `str`
        The path of the ``.cfg`` file, e.g. ``"<build_root>/ups/afw.cfg"``.
    """
    return os.path.join(build_root, "ups", package_name + ".cfg")


def output_path(build_root: str, package_name: str) -> str:
    """Return the path of a package's generated ``.pc`` file.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Returns
    -------
    path : `str`
        The path of the generated file, e.g.
        ``"<build_root>/lib/pkgconfig/lsst_afw.pc"``.
    """
    return os.path.join(build_root, "lib", "pkgconfig", module_name(package_name) + ".pc")


def check_single_format(build_root: str, package_name: str) -> None:
    """Check that a package uses at most one dependency-description format.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Raises
    ------
    PkgConfigError
        Raised if both `template_path` and `cfg_path` exist for
        `package_name`, naming both paths.  Nothing is raised if zero or
        one of the two files exists.
    """
    template = template_path(build_root, package_name)
    cfg = cfg_path(build_root, package_name)
    if os.path.exists(template) and os.path.exists(cfg):
        raise PkgConfigError(
            f"Package {package_name!r} has both a pkg-config template ({template}) and a "
            f"legacy configuration file ({cfg}); a package must use only one of the two formats."
        )


def write_pc_from_template(template: str, output: str, version: str) -> bool:
    """Write a ``.pc`` file from a template, substituting the version.

    Parameters
    ----------
    template : `str`
        Path of the template file to read.  Every occurrence of
        `VERSION_TOKEN` is replaced with `version`; no other substitution
        is performed.
    output : `str`
        Path of the ``.pc`` file to write.  Its parent directory is
        created if it does not already exist.
    version : `str`
        The version string to substitute for `VERSION_TOKEN`.

    Returns
    -------
    wrote : `bool`
        `True` if `output` was written or overwritten, `False` if its
        content already matched the substituted template and it was left
        untouched.

    Raises
    ------
    PkgConfigError
        Raised if `VERSION_TOKEN` does not appear anywhere in `template`,
        naming `template`.
    """
    with open(template) as f:
        contents = f.read()
    if VERSION_TOKEN not in contents:
        raise PkgConfigError(f"Template {template} does not contain the {VERSION_TOKEN} token")
    new_contents = contents.replace(VERSION_TOKEN, version)

    if os.path.exists(output):
        with open(output) as f:
            existing_contents = f.read()
        if existing_contents == new_contents:
            return False

    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w") as f:
        f.write(new_contents)
    return True


def remove_generated_pc(build_root: str, package_name: str) -> bool:
    """Remove a package's generated ``.pc`` file, as ``scons --clean`` does.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    package_name : `str`
        The EUPS product name, e.g. ``"afw"``.

    Returns
    -------
    removed : `bool`
        `True` if `output_path` existed and was removed, `False` if there
        was nothing to remove.  When the file is removed and its
        ``lib/pkgconfig`` directory is left empty, that directory is
        removed too; ``lib/`` itself is never touched.

    Notes
    -----
    Only this one file is removed, rather than every ``*.pc`` file in the
    tree, so that ``.pc`` files tracked in a package's repository (such as
    sconsUtils's own static shims) survive a clean.
    """
    output = output_path(build_root, package_name)
    if not os.path.exists(output):
        return False
    os.remove(output)
    directory = os.path.dirname(output)
    if not os.listdir(directory):
        os.rmdir(directory)
    return True


def _dedup_preserve_order(entries: list[str]) -> list[str]:
    """Remove duplicate entries, keeping the first occurrence of each."""
    seen: set[str] = set()
    result: list[str] = []
    for entry in entries:
        if entry in seen:
            continue
        seen.add(entry)
        result.append(entry)
    return result


def build_search_path(build_root: str, environ: Mapping[str, str]) -> list[str]:
    """Build the ``PKG_CONFIG_PATH`` search path sconsUtils uses.

    Parameters
    ----------
    build_root : `str`
        Absolute path to the root of the package currently being built.
    environ : `~collections.abc.Mapping` [`str`, `str`]
        Environment variables to scan, in the style of `os.environ`.

    Returns
    -------
    search_path : `list` [`str`]
        Directories to search, in priority order, with duplicates removed
        (the first occurrence of a given directory wins).  The order is:

        1. ``<build_root>/lib/pkgconfig``, so the package being built finds
           its own freshly written file.
        2. ``<value>/lib/pkgconfig`` for every environment variable matching
           ``^\\w+_DIR$`` whose directory exists, in the same way ``cfgPath``
           is built today in `state.py`.
        3. `static_shim_dir`, the static shims, when it exists.
        4. ``<build_root>/.sconf_temp/pkgconfig``, the configure-time
           generated shims.
        5. Whatever ``PKG_CONFIG_PATH`` the user already had.
    """
    search_path: list[str] = [os.path.join(build_root, "lib", "pkgconfig")]

    for key, value in environ.items():
        match = _DIR_VAR_RE.match(key)
        if not match or match.group("extra"):
            continue
        candidate = os.path.join(value, "lib", "pkgconfig")
        if os.path.isdir(candidate):
            search_path.append(candidate)

    static_dir = static_shim_dir()
    if static_dir is not None:
        search_path.append(static_dir)

    search_path.append(os.path.join(build_root, GENERATED_SHIM_SUBDIR))

    existing = environ.get("PKG_CONFIG_PATH")
    if existing:
        search_path.extend(existing.split(os.pathsep))

    return _dedup_preserve_order(search_path)


def find_executable(environ: Mapping[str, str] | None = None) -> str:
    """Find the pkg-config implementation to run.

    Parameters
    ----------
    environ : `~collections.abc.Mapping` [`str`, `str`], optional
        Environment variables to consult, in the style of `os.environ`,
        which is the default.

    Returns
    -------
    executable : `str`
        Path of the executable.  This is ``$PKG_CONFIG`` if that is set,
        as for other build tools.  Otherwise it is the first ``pkgconf`` or
        ``pkg-config`` on ``PATH``, preferring ``pkgconf`` within a
        directory, so that an earlier directory always wins.

    Raises
    ------
    PkgConfigError
        Raised if ``$PKG_CONFIG`` is set but cannot be found, or if it is
        unset and neither name is on ``PATH``.
    """
    if environ is None:
        environ = os.environ
    path = environ.get("PATH", os.defpath)
    requested = environ.get("PKG_CONFIG")
    if requested:
        executable = shutil.which(requested, path=path)
        if executable is None:
            raise PkgConfigError(f"PKG_CONFIG={requested} was not found")
        return executable
    for directory in path.split(os.pathsep):
        for name in _EXECUTABLE_NAMES:
            executable = shutil.which(name, path=directory)
            if executable is not None:
                return executable
    raise PkgConfigError(f"neither {' nor '.join(_EXECUTABLE_NAMES)} was found on PATH")


class PkgConfig:
    """A runner for a pkg-config implementation such as ``pkgconf``.

    Parameters
    ----------
    search_path : `~collections.abc.Sequence` [`str`]
        Directories to place on ``PKG_CONFIG_PATH``, in priority order.
    conda_prefix : `str` or `None`
        The active conda prefix, as returned by
        `lsst.sconsUtils.utils.get_conda_prefix`.  Every invocation passes
        this as ``--define-variable=conda_prefix=<conda_prefix>``.  Builds
        without a conda environment are unsupported, so `None` is rejected.
    executable : `str`, optional
        Path to the executable.  Defaults to the one `find_executable`
        returns.

    Raises
    ------
    PkgConfigError
        Raised if `executable` is not given and `find_executable` fails, or
        if `conda_prefix` is `None`.

    Notes
    -----
    The result of every invocation is cached for the lifetime of the
    instance, because resolving several packages with overlapping closures
    repeats the same per-module queries.  An instance must therefore not be
    reused once a ``.pc`` file it may already have read has changed.
    """

    def __init__(
        self,
        search_path: Sequence[str],
        conda_prefix: str | None,
        executable: str | None = None,
    ) -> None:
        if conda_prefix is None:
            raise PkgConfigError("sconsUtils requires a conda environment; CONDA_PREFIX is not set")
        if executable is None:
            executable = find_executable()
        self.executable: str = executable
        self._search_path = list(search_path)
        self._conda_prefix = conda_prefix
        # pkg-config's own default search path; queried on first use by
        # _default_search_path().
        self._default_path: list[str] | None = None
        # Completed invocations, keyed by their arguments; see _invoke().
        self._results: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {}

    def _invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Run the executable with `args` and return the completed process.

        The ``--define-variable=conda_prefix=...`` argument is always
        prepended.  This never raises on a non-zero exit status; callers
        decide how to interpret the result.  The executable is run only the
        first time a given `args` is seen; later calls return the cached
        result.
        """
        if args in self._results:
            return self._results[args]
        env = dict(os.environ)
        env["PKG_CONFIG_PATH"] = os.pathsep.join(self._search_path)
        env["PKG_CONFIG_ALLOW_SYSTEM_CFLAGS"] = "1"
        env["PKG_CONFIG_ALLOW_SYSTEM_LIBS"] = "1"
        command = [
            self.executable,
            f"--define-variable=conda_prefix={self._conda_prefix}",
            *args,
        ]
        result = subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
        )
        self._results[args] = result
        return result

    def run(self, *args: str) -> str:
        """Run the executable with the given arguments and return its output.

        Parameters
        ----------
        *args : `str`
            Arguments to pass to the executable, after the
            ``--define-variable=conda_prefix=...`` argument that is always
            prepended.

        Returns
        -------
        stdout : `str`
            The standard output of the command, as text.

        Raises
        ------
        PkgConfigError
            Raised if the executable exits with a non-zero status.  The
            exception message includes the command's standard error.
        """
        result = self._invoke(*args)
        if result.returncode != 0:
            raise PkgConfigError(
                f"{os.path.basename(self.executable)} {' '.join(args)} failed with exit status "
                f"{result.returncode}: {result.stderr.strip()}"
            )
        return result.stdout

    def exists(self, module: str) -> bool:
        """Return whether `module` can be found on the search path.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.

        Returns
        -------
        exists : `bool`
            `True` if the module exists, `False` otherwise.  This never
            raises, even if `module` cannot be found.
        """
        return self._invoke("--exists", module).returncode == 0

    def missing_reason(self, module: str) -> str | None:
        """Return why `module` cannot be used, or `None` if it exists.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.

        Returns
        -------
        reason : `str` or `None`
            `None` if `exists` would be `True`, otherwise pkg-config's own
            explanation, which names the module that is actually missing:
            `module` itself, or one of the modules in its ``Requires``.
        """
        result = self._invoke("--print-errors", "--exists", module)
        if result.returncode == 0:
            return None
        return result.stderr.strip() or f"{module} was not found"

    def present(self, module: str) -> bool:
        """Return whether a ``.pc`` file for `module` is on the search path.

        Unlike `exists`, this is `True` even if the ``Requires`` of
        `module` cannot be satisfied, so that a broken module can be told
        apart from a missing one.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.

        Returns
        -------
        present : `bool`
            `True` if a ``<module>.pc`` file exists in a directory of the
            search path or of pkg-config's own default search path, `False`
            otherwise.  This never raises.

        Notes
        -----
        This looks for the file itself rather than asking pkg-config,
        because no pkg-config query reliably succeeds for a module whose
        ``Requires`` are missing: pkg-config 0.29.2 still answers
        ``--modversion`` for one, but pkgconf does not.
        """
        filename = module + ".pc"
        if any(os.path.isfile(os.path.join(d, filename)) for d in self._search_path):
            return True
        return any(os.path.isfile(os.path.join(d, filename)) for d in self._default_search_path())

    def _default_search_path(self) -> list[str]:
        """Return the directories pkg-config searches after
        ``PKG_CONFIG_PATH``.

        This is ``PKG_CONFIG_LIBDIR`` if that is set, since it replaces the
        compiled-in default, and otherwise the default as reported by
        ``--variable=pc_path pkg-config``, which both pkgconf and
        pkg-config support.  The result is computed once and cached; it is
        empty if the query fails.
        """
        if self._default_path is None:
            value = os.environ.get("PKG_CONFIG_LIBDIR")
            if value is None:
                result = self._invoke("--variable=pc_path", "pkg-config")
                value = result.stdout.strip() if result.returncode == 0 else ""
            self._default_path = [d for d in value.split(os.pathsep) if d]
        return self._default_path

    def modversion(self, module: str) -> str:
        """Return the version of `module`.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.

        Returns
        -------
        version : `str`
            The module's version, as reported by ``pkg-config
            --modversion``.
        """
        return self.run("--modversion", module).strip()

    def variable(self, module: str, name: str) -> str | None:
        """Return the value of a pkg-config variable.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.
        name : `str`
            The name of the variable.

        Returns
        -------
        value : `str` or `None`
            The variable's value, or `None` if it is unset or empty.
        """
        value = self.run(f"--variable={name}", module).strip()
        return value or None

    def requires(self, module: str) -> list[str]:
        """Return the modules `module` directly requires.

        Parameters
        ----------
        module : `str`
            The pkg-config module name to look up.

        Returns
        -------
        requires : `list` [`str`]
            The module names listed in `module`'s ``Requires`` field, in
            order, with any version constraint (e.g. ``"foo >= 1.2"``)
            stripped down to just the module name.
        """
        requires = []
        for line in self.run("--print-requires", module).splitlines():
            line = line.strip()
            if not line:
                continue
            requires.append(line.split()[0])
        return requires

    def closure(self, modules: Sequence[str]) -> list[str]:
        """Return the transitive closure of `modules` under ``Requires``.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to start from.

        Returns
        -------
        closure : `list` [`str`]
            Every module reachable from `modules`, depth-first, in
            first-visit order, with each module appearing only once.

        Raises
        ------
        CyclicDependencyError
            Raised if a cycle is found in the ``Requires`` graph.  The
            exception message lists the modules on the cycle, in path
            order (e.g. ``"a -> b -> a"``).
        PkgConfigError
            Raised if a module cannot be queried.  pkgconf 2 refuses every
            query about a module on a cycle, so with it a cycle is
            reported this way instead.
        """
        result: list[str] = []
        visited: set[str] = set()

        def visit(module: str, path: list[str]) -> None:
            if module in path:
                cycle = path[path.index(module) :] + [module]
                raise CyclicDependencyError(" -> ".join(cycle))
            if module in visited:
                return
            visited.add(module)
            result.append(module)
            for dependency in self.requires(module):
                visit(dependency, path + [module])

        for module in modules:
            visit(module, [])
        return result

    def cflags_only_I(self, modules: Sequence[str]) -> list[str]:
        """Return the ``-I`` include directories for `modules`.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.

        Returns
        -------
        directories : `list` [`str`]
            Include directories, in pkg-config's order, with the ``-I``
            prefix stripped.
        """
        return self._cflags(modules)[0]

    def cflags_only_other(self, modules: Sequence[str]) -> list[str]:
        """Return the non-``-I`` compiler flags for `modules`.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.

        Returns
        -------
        flags : `list` [`str`]
            Compiler flags other than ``-I``, in pkg-config's order.
            Options with a separate argument, such as ``-isystem DIR``,
            are included here whichever implementation is run.
        """
        return self._cflags(modules)[1]

    def _cflags(self, modules: Sequence[str]) -> tuple[list[str], list[str]]:
        """Partition the ``--cflags`` output for `modules` into include
        directories and other flags.

        Implementations disagree on where options such as ``-isystem DIR``
        belong: pkg-config 0.29 reports them in ``--cflags-only-I`` while
        pkgconf reports them in ``--cflags-only-other``.  Only tokens that
        start with ``-I`` are treated as include directories, so the result
        does not depend on the implementation.  Tokens keep their
        ``--cflags`` order within each list; pkg-config 0.29 emits every
        flag it does not classify as an include before those it does, so
        e.g. ``-DA`` may precede an earlier ``-isystem /a``.  A bare ``-I``
        is dropped, as in `_split_flags`.
        """
        include_dirs: list[str] = []
        other: list[str] = []
        for token in self._split_flags("--cflags", modules):
            if token.startswith("-I"):
                if token[2:]:
                    include_dirs.append(token[2:])
            else:
                other.append(token)
        return include_dirs, other

    def libs_only_L(self, modules: Sequence[str]) -> list[str]:
        """Return the ``-L`` library directories for `modules`.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.

        Returns
        -------
        directories : `list` [`str`]
            Library search directories, in pkg-config's order, with the
            ``-L`` prefix stripped.
        """
        return self._split_flags("--libs-only-L", modules, "-L")

    def libs_only_l(self, modules: Sequence[str]) -> list[str]:
        """Return the ``-l`` library names for `modules`.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.

        Returns
        -------
        names : `list` [`str`]
            Library names, in pkg-config's order, with the ``-l`` prefix
            stripped.
        """
        return self._split_flags("--libs-only-l", modules, "-l")

    def libs_only_other(self, modules: Sequence[str]) -> list[str]:
        """Return the non-``-L``/``-l`` linker flags for `modules`.

        Parameters
        ----------
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.

        Returns
        -------
        flags : `list` [`str`]
            Linker flags other than ``-L`` and ``-l``, in pkg-config's
            order.
        """
        return self._split_flags("--libs-only-other", modules)

    def _split_flags(self, query: str, modules: Sequence[str], prefix: str | None = None) -> list[str]:
        """Run `query` over `modules` and split the result into tokens.

        Parameters
        ----------
        query : `str`
            The pkg-config flag query to run, e.g. ``"--cflags-only-I"``.
        modules : `~collections.abc.Sequence` [`str`]
            The pkg-config module names to query.  If empty, pkg-config is
            not invoked and an empty list is returned.
        prefix : `str` or `None`, optional
            A two-character prefix (e.g. ``"-I"``) to strip from each
            token.  If `None`, tokens are returned unchanged.

        Returns
        -------
        tokens : `list` [`str`]
            The split, optionally unprefixed, tokens.  Tokens that are
            empty once unprefixed, such as a bare ``-I``, are dropped.
        """
        if not modules:
            return []
        tokens = shlex.split(self.run(query, *modules))
        if prefix is not None:
            tokens = [token[len(prefix) :] for token in tokens]
        return [token for token in tokens if token]


@dataclasses.dataclass
class ResolvedDependencies:
    """The result of resolving a package's dependencies through pkg-config.

    This is a plain description of what the build needs; it holds no SCons
    objects, so it can be used both to populate an SCons environment and to
    synthesize a legacy configuration.
    """

    modules: list[str]
    """Transitive closure of the module set, primary module first."""

    cpppath: list[str]
    """Include directories belonging to ``lsst_*`` modules in the closure,
    normalized with `os.path.realpath`; these are dependency-scanned."""

    xcpppath: list[str]
    """All other include directories, normalized with `os.path.realpath`;
    these are treated as system headers."""

    ccflags: list[str | tuple[str, str]]
    """Compiler flags other than ``-I``.  An option whose argument is a
    separate token, such as ``-isystem /a``, is a tuple of the two, so that
    SCons de-duplicates it as one flag."""

    libpath: list[str]
    """Library search directories, with the ``-L`` prefix stripped."""

    linkflags: list[str | tuple[str, str]]
    """Linker flags other than ``-L`` and ``-l``, with an option and a
    separate argument, such as ``-framework Accelerate``, paired into a
    tuple as in `ccflags`."""

    libs: dict[str, list[str]]
    """Library names without the ``-l`` prefix, keyed by category
    (``"main"``, ``"python"``, ``"test"``)."""

    doxygen: dict[str, list[str]]
    """Doxygen tag files (``"tags"``) and include files (``"includes"``)."""

    versions: dict[str, str]
    """Version of every module in the closure, keyed by module name with a
    leading `MODULE_PREFIX` stripped."""


def _group_flags(tokens: Sequence[str]) -> list[str | tuple[str, str]]:
    """Pair each option in `_OPTIONS_WITH_ARGUMENT` with its argument.

    The pair becomes a tuple, as SCons's ``ParseFlags`` does, so that
    ``AppendUnique`` treats e.g. ``-framework Accelerate`` as one flag
    rather than de-duplicating ``-framework`` on its own.  SCons expands a
    tuple into its elements on the command line.  An option with nothing
    after it is kept as a plain string.
    """
    grouped: list[str | tuple[str, str]] = []
    tokens = list(tokens)
    i = 0
    while i < len(tokens):
        if tokens[i] in _OPTIONS_WITH_ARGUMENT and i + 1 < len(tokens):
            grouped.append((tokens[i], tokens[i + 1]))
            i += 2
        else:
            grouped.append(tokens[i])
            i += 1
    return grouped


def _strip_module_prefix(module: str) -> str:
    """Return `module` with a leading `MODULE_PREFIX` removed, if present."""
    return module[len(MODULE_PREFIX) :] if module.startswith(MODULE_PREFIX) else module


def _variable_values(pkgconfig: PkgConfig, modules: Sequence[str], name: str) -> list[str]:
    """Return the set values of variable `name` over `modules`, in order."""
    values = []
    for module in modules:
        value = pkgconfig.variable(module, name)
        if value is not None:
            values.append(value)
    return values


def _library_union(pkgconfig: PkgConfig, modules: Sequence[str], name: str) -> list[str]:
    """Return the de-duplicated union of a library-list variable.

    Each value is split on whitespace; tokens starting with ``-l`` have
    that prefix stripped and any other token is kept unchanged.
    """
    libraries = []
    for value in _variable_values(pkgconfig, modules, name):
        for token in value.split():
            libraries.append(token[2:] if token.startswith("-l") else token)
    return _dedup_preserve_order(libraries)


def _route_includes(
    pkgconfig: PkgConfig, flag_modules: Sequence[str], modules: Sequence[str], conda_prefix: str
) -> tuple[list[str], list[str]]:
    """Split the ``-I`` directories of `flag_modules` into internal and
    external include paths.

    A directory is internal if its realpath equals the realpath of the
    ``includedir`` of some ``lsst_*`` module in `modules`, except that
    ``<conda_prefix>/include`` is always external.  Every other directory
    is external.  Both returned lists hold realpath'd directories, in
    pkg-config's order, with duplicates removed.
    """
    lsst_includes = {
        os.path.realpath(includedir)
        for includedir in _variable_values(
            pkgconfig, [m for m in modules if m.startswith(MODULE_PREFIX)], "includedir"
        )
    }
    conda_include = os.path.realpath(os.path.join(conda_prefix, "include"))
    cpppath: list[str] = []
    xcpppath: list[str] = []
    for directory in pkgconfig.cflags_only_I(flag_modules):
        resolved = os.path.realpath(directory)
        if resolved != conda_include and resolved in lsst_includes:
            cpppath.append(resolved)
        else:
            xcpppath.append(resolved)
    return _dedup_preserve_order(cpppath), _dedup_preserve_order(xcpppath)


def resolve(
    package_name: str, pkgconfig: PkgConfig, conda_prefix: str, include_build_requires: bool = True
) -> ResolvedDependencies:
    """Resolve a package's dependencies through pkg-config.

    Parameters
    ----------
    package_name : `str`
        The EUPS product name of the primary package, e.g. ``"afw"``.
    pkgconfig : `PkgConfig`
        The runner used for every pkg-config query.
    conda_prefix : `str`
        The active conda prefix.  ``<conda_prefix>/include`` is always
        routed to `ResolvedDependencies.xcpppath`.
    include_build_requires : `bool`, optional
        If `True` (the default), the module set also includes every module
        named in the primary module's ``lsst_build_requires`` variable.

    Returns
    -------
    resolved : `ResolvedDependencies`
        The resolved dependencies.  Flag queries are run once over the
        module set (the primary plus any build requirements), letting
        pkg-config expand ``Requires`` itself; per-module variables and
        versions are read for every module in the closure.

    Raises
    ------
    PkgConfigError
        Raised if the primary module or any of its build requirements
        cannot be used, with pkg-config's explanation, which names the
        missing module even when it is one of their ``Requires``.
    CyclicDependencyError
        Raised if the ``Requires`` graph contains a cycle.
    """
    primary = module_name(package_name)
    reason = pkgconfig.missing_reason(primary)
    if reason is not None:
        raise PkgConfigError(
            f"pkg-config module {primary} for package {package_name!r} is unusable: {reason}"
        )
    module_set = [primary]
    if include_build_requires:
        for required in (pkgconfig.variable(primary, "lsst_build_requires") or "").split():
            reason = pkgconfig.missing_reason(required)
            if reason is not None:
                raise PkgConfigError(
                    f"pkg-config module {required}, listed in lsst_build_requires of {primary}, "
                    f"is unusable: {reason}"
                )
            module_set.append(required)
    module_set = _dedup_preserve_order(module_set)

    modules = pkgconfig.closure(module_set)
    lsst_modules = [m for m in modules if m.startswith(MODULE_PREFIX)]
    cpppath, xcpppath = _route_includes(pkgconfig, module_set, modules, conda_prefix)

    return ResolvedDependencies(
        modules=modules,
        cpppath=cpppath,
        xcpppath=xcpppath,
        ccflags=_group_flags(pkgconfig.cflags_only_other(module_set)),
        libpath=_dedup_preserve_order(pkgconfig.libs_only_L(module_set)),
        linkflags=_group_flags(pkgconfig.libs_only_other(module_set)),
        libs={
            "main": pkgconfig.libs_only_l(module_set),
            "python": _library_union(pkgconfig, modules, "lsst_python_libs"),
            "test": _library_union(pkgconfig, modules, "lsst_test_libs"),
        },
        doxygen={
            "tags": _variable_values(pkgconfig, [m for m in lsst_modules if m != primary], "doxygen_tag"),
            "includes": _variable_values(pkgconfig, lsst_modules, "doxygen_include"),
        },
        versions={_strip_module_prefix(m): pkgconfig.modversion(m) for m in modules},
    )


def apply_to_env(env: Any, resolved: ResolvedDependencies) -> None:
    """Update an SCons environment with a package's resolved dependencies.

    Parameters
    ----------
    env : `SCons.Environment.Environment`
        The environment to update.  Its ``CPPPATH``, ``XCPPPATH`` and
        ``LIBPATH`` have the resolved directories prepended, and its
        ``CCFLAGS`` and ``LINKFLAGS`` have the resolved flags appended,
        skipping entries already present.  Its ``libs`` and ``doxygen``
        attributes are replaced with copies of the resolved values.
    resolved : `ResolvedDependencies`
        The resolved dependencies, as returned by `resolve`.

    Notes
    -----
    Unlike the ``.cfg`` path, the library lists are not reversed, because
    pkg-config already emits a dependent's libraries before those of the
    modules it depends on.
    """
    env.PrependUnique(CPPPATH=resolved.cpppath, XCPPPATH=resolved.xcpppath, LIBPATH=resolved.libpath)
    env.AppendUnique(CCFLAGS=resolved.ccflags, LINKFLAGS=resolved.linkflags)
    env.libs = {k: list(v) for k, v in resolved.libs.items()}
    env.doxygen = {k: list(v) for k, v in resolved.doxygen.items()}


class PkgConfigDependencies:
    """The dependencies of a package configured through pkg-config.

    This is stored as ``env.dependencies`` in place of a
    `~lsst.sconsUtils.dependencies.PackageTree` when the package being
    built has a pkg-config template.

    Parameters
    ----------
    package_name : `str`
        The EUPS product name of the package being built.
    resolved : `ResolvedDependencies`
        The resolved dependencies of that package.
    """

    def __init__(self, package_name: str, resolved: ResolvedDependencies) -> None:
        self.name = package_name
        self.resolved = resolved

    @property
    def versions(self) -> dict[str, str | None]:
        """Version of every module in the dependency closure except the
        package's own, keyed by module name with a leading `MODULE_PREFIX`
        stripped (`dict` [`str`, `str` or `None`]).

        The package itself is left out, as
        `~lsst.sconsUtils.dependencies.PackageTree.versions` leaves out the
        primary package, so that ``__dependency_versions__`` lists only
        dependencies.
        """
        return {name: version for name, version in self.resolved.versions.items() if name != self.name}


class SyntheticConfiguration:
    """A ``.cfg``-style configuration synthesized from pkg-config.

    This stands in for the ``config`` object of a ``.cfg`` module when a
    package built through the ``.cfg`` path depends on a package that has
    been converted to a pkg-config template and no longer ships a ``.cfg``
    file.  It provides the attributes and the ``configure`` method that
    `~lsst.sconsUtils.dependencies.PackageTree` uses, without depending on
    `~lsst.sconsUtils.dependencies.Configuration`.

    Parameters
    ----------
    name : `str`
        The EUPS product name of the converted package.
    resolved : `ResolvedDependencies`
        The resolved dependencies of that package, as returned by
        `resolve`.  These already cover the package's whole closure.

    Notes
    -----
    The library lists are stored reversed, because
    `~lsst.sconsUtils.dependencies.PackageTree.configure` reverses every
    library list after configuring all packages; the final order is then
    pkg-config's own, which already places a dependent's libraries before
    those of the modules it depends on.
    """

    def __init__(self, name: str, resolved: ResolvedDependencies) -> None:
        self.name = name
        self.version = resolved.versions[name]
        self.libs = {target: list(reversed(libs)) for target, libs in resolved.libs.items()}
        self.paths = {
            "CPPPATH": list(resolved.cpppath),
            "XCPPPATH": list(resolved.xcpppath),
            "LIBPATH": list(resolved.libpath),
        }
        self.doxygen = {key: list(value) for key, value in resolved.doxygen.items()}
        self.provides = {"headers": (), "libs": tuple(resolved.libs["main"])}
        self._ccflags = list(resolved.ccflags)
        self._linkflags = list(resolved.linkflags)

    def configure(self, conf: Any, packages: Mapping[str, Any], build: bool = True) -> bool:
        """Update an SCons environment to make use of the package.

        This has the same effect on ``conf.env`` as
        `lsst.sconsUtils.dependencies.Configuration.configure`, and also
        appends the package's compiler and linker flags.

        Parameters
        ----------
        conf : `SCons.Configure`
            An SCons Configure context.  The SCons Environment ``conf.env``
            is updated.
        packages : `~collections.abc.Mapping`
            The configuration modules of all dependencies; unused, because
            pkg-config has already flattened the closure.
        build : `bool`, optional
            If True, this is the package currently being built, and its
            Doxygen tag files are not added.

        Returns
        -------
        success : `bool`
            Always `True`.
        """
        # Imported here so that this module stays free of SCons imports;
        # this method is only ever called from inside an SCons build.
        from . import state

        log = state.log
        assert log is not None, "sconsUtils state has not been initialized"
        conf.env.PrependUnique(**self.paths)
        conf.env.AppendUnique(CCFLAGS=self._ccflags, LINKFLAGS=self._linkflags)
        log.info(f"Configuring package '{self.name}'.")
        # Synthesized closures overlap, so a shared dependency's files may
        # already be there.
        keys = ["includes"] if build else ["includes", "tags"]
        for key in keys:
            for path in self.doxygen[key]:
                if path not in conf.env.doxygen[key]:
                    conf.env.doxygen[key].append(path)
        for target, libs in self.libs.items():
            if target not in conf.env.libs:
                conf.env.libs[target] = libs.copy()
                log.info(f"Adding '{libs}' libraries to target '{target}'.")
            else:
                for lib in libs:
                    if lib not in conf.env.libs[target]:
                        conf.env.libs[target].append(lib)
                        log.info(f"Adding '{lib}' library to target '{target}'.")
        return True


def synthesize_cfg_module(name: str, pkgconfig: PkgConfig, conda_prefix: str) -> types.SimpleNamespace:
    """Synthesize a ``.cfg`` configuration module from pkg-config.

    Parameters
    ----------
    name : `str`
        The EUPS product name of a package with a ``lsst_<name>`` module
        on the pkg-config search path.
    pkgconfig : `PkgConfig`
        The runner used for every pkg-config query.
    conda_prefix : `str`
        The active conda prefix.

    Returns
    -------
    module : `types.SimpleNamespace`
        An object with three attributes:

        ``dependencies``
            An empty `dict`, because pkg-config has already flattened the
            closure, so there is nothing left for
            `~lsst.sconsUtils.dependencies.PackageTree` to recurse into.
        ``config``
            A `SyntheticConfiguration` covering the whole closure.  The
            package's ``lsst_build_requires`` are not included, because a
            dependency's build-only requirements are never applied to the
            package consuming it.  Unlike in `resolve`, the package's own
            ``doxygen_tag`` is included, ahead of those of the modules it
            requires.
        ``provided``
            The version of every other module in the closure, keyed by
            module name with a leading `MODULE_PREFIX` stripped (`dict`
            [`str`, `str`]), so that they can still be listed as
            dependencies.

    Raises
    ------
    PkgConfigError
        Raised if the module is missing or its ``Requires`` cannot be
        satisfied, with pkg-config's own explanation, or if it cannot be
        resolved for another reason; see `resolve`.
    """
    resolved = resolve(name, pkgconfig, conda_prefix, include_build_requires=False)
    # resolve() leaves out the primary module's own tag file, which only the
    # package being built must do; a dependency's tag file is wanted, as
    # with a .cfg dependency that sets hasDoxygenTag.
    tag = pkgconfig.variable(module_name(name), "doxygen_tag")
    if tag is not None:
        resolved.doxygen["tags"].insert(0, tag)
    provided = {other: version for other, version in resolved.versions.items() if other != name}
    return types.SimpleNamespace(
        dependencies={}, config=SyntheticConfiguration(name, resolved), provided=provided
    )


def _write_if_changed(output: str, contents: str) -> bool:
    """Write `contents` to `output` unless it already has that content.

    Parameters
    ----------
    output : `str`
        Path of the file to write.  Its parent directory is created if it
        does not already exist.
    contents : `str`
        The full content to write.

    Returns
    -------
    wrote : `bool`
        `True` if `output` was written or overwritten, `False` if its
        content already matched `contents` and it was left untouched.
    """
    if os.path.exists(output):
        with open(output) as f:
            if f.read() == contents:
                return False
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w") as f:
        f.write(contents)
    return True


def static_shim_dir() -> str | None:
    """Return the directory of sconsUtils' static pkg-config shims.

    Returns
    -------
    directory : `str` or `None`
        The ``pkgconfig_shims`` directory installed alongside this module,
        whether sconsUtils is set up by EUPS or installed with pip, or
        `None` if that directory does not exist.
    """
    candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pkgconfig_shims")
    if not os.path.isdir(candidate):
        return None
    return candidate


class _ShimSkippedError(Exception):
    """Raised by a shim generator that cannot write its shim; the message
    says why."""


def _write_numpy_shim(directory: str) -> str:
    """Generate ``numpy.pc`` in `directory` and return its path.

    Runs the ``python`` found on ``PATH`` once to read both
    ``numpy.__version__`` and ``numpy.get_include()``.  If that invocation
    fails, for example because ``numpy`` is not importable, nothing is
    written and `_ShimSkippedError` is raised; an environment without numpy
    simply has no use for the shim.
    """
    try:
        output = subprocess.check_output(
            [
                "python",
                "-c",
                "import numpy; print(numpy.__version__); print(numpy.get_include())",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, OSError) as err:
        raise _ShimSkippedError(f"numpy is not importable by the python on PATH ({err})") from None
    lines = output.splitlines()
    if len(lines) < 2:
        raise _ShimSkippedError(f"unexpected output from the python on PATH: {output!r}")
    version, include = lines[0].strip(), lines[1].strip()
    contents = f"Name: numpy\nDescription: NumPy C API\nVersion: {version}\nCflags: -I{include}\nLibs:\n"
    output_file = os.path.join(directory, "numpy.pc")
    _write_if_changed(output_file, contents)
    return output_file


def _write_starlink_ast_shim(directory: str) -> str:
    """Generate ``starlink_ast.pc`` in `directory` and return its path.

    Runs the ``ast_link`` script found on ``PATH`` through ``sh``, as
    ``configs/starlink_ast.cfg`` does, to learn the library list.  If
    ``ast_link`` cannot be found or fails, nothing is written and
    `_ShimSkippedError` is raised.
    """
    ast_link = shutil.which("ast_link")
    if ast_link is None:
        raise _ShimSkippedError("ast_link was not found on PATH")
    try:
        libs = subprocess.check_output(["sh", ast_link], text=True)
    except (subprocess.CalledProcessError, OSError) as err:
        raise _ShimSkippedError(f"running {ast_link} failed ({err})") from None
    libs = " ".join(libs.split())
    contents = (
        "conda_prefix=${pcfiledir}/../..\n\n"
        "Name: starlink_ast\n"
        "Description: Starlink AST world coordinate system library\n"
        "Version: unknown\n"
        "Cflags: -I${conda_prefix}/include/star\n"
        f"Libs: {libs}\n"
    )
    output_file = os.path.join(directory, "starlink_ast.pc")
    _write_if_changed(output_file, contents)
    return output_file


def write_shims(directory: str, static_dir: str | None = None, skipped: list[str] | None = None) -> list[str]:
    """Write every pkg-config shim sconsUtils knows about into `directory`.

    Parameters
    ----------
    directory : `str`
        Directory to write into.  Created if it does not already exist.
    static_dir : `str` or `None`, optional
        Directory holding the static shims to copy.  Defaults to
        `static_shim_dir`.  If that is also `None`, no static shims are
        copied.
    skipped : `list` [`str`] or `None`, optional
        If given, a message is appended to this list for every generated
        shim that could not be written, naming the shim and saying why,
        e.g. because ``numpy`` is not importable.  Skipping a shim is not
        an error.

    Returns
    -------
    written : `list` [`str`]
        The paths, under `directory`, of every shim that exists there
        after this call: every ``*.pc`` copied from `static_dir`, plus
        ``numpy.pc`` and ``starlink_ast.pc`` if they could be generated.
        This list is returned regardless of whether a given file's
        content actually changed; a file already present with identical
        content is still included, and its modification time is left
        untouched.
    """
    os.makedirs(directory, exist_ok=True)
    if static_dir is None:
        static_dir = static_shim_dir()

    written: list[str] = []
    if static_dir is not None:
        for source in sorted(glob.glob(os.path.join(static_dir, "*.pc"))):
            output_file = os.path.join(directory, os.path.basename(source))
            with open(source) as f:
                contents = f.read()
            _write_if_changed(output_file, contents)
            written.append(output_file)

    for name, generator in (("numpy.pc", _write_numpy_shim), ("starlink_ast.pc", _write_starlink_ast_shim)):
        try:
            written.append(generator(directory))
        except _ShimSkippedError as err:
            if skipped is not None:
                skipped.append(f"Not writing pkg-config shim {name}: {err}")

    return written


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``sconsUtils-write-pkgconfig-shims`` console script.

    Parameters
    ----------
    argv : `~collections.abc.Sequence` [`str`] or `None`, optional
        Command-line arguments, not including the program name.  Defaults
        to `sys.argv[1:]`.

    Returns
    -------
    status : `int`
        ``0`` on success, or ``1`` if the static shims could not be found,
        in which case nothing is written.  A generated shim that cannot be
        written is not an error, but the reason is printed to standard
        error.
    """
    parser = argparse.ArgumentParser(description="Write sconsUtils' pkg-config shims into a directory.")
    parser.add_argument("directory", help="Directory to write the shims into.")
    args = parser.parse_args(argv)
    static_dir = static_shim_dir()
    if static_dir is None:
        print("sconsUtils' static pkg-config shims are not installed; nothing was written.", file=sys.stderr)
        return 1
    skipped: list[str] = []
    write_shims(args.directory, static_dir=static_dir, skipped=skipped)
    for message in skipped:
        print(f"{message}.", file=sys.stderr)
    return 0
