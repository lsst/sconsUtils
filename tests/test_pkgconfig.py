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

"""Tests for `lsst.sconsUtils.pkgconfig`."""

import contextlib
import glob
import io
import os
import shutil
import stat
import subprocess
import tempfile
import types
import unittest
from unittest import mock

import SCons.Environment
from lsst.sconsUtils import dependencies, pkgconfig, state
from lsst.sconsUtils.pkgconfig import (
    GENERATED_SHIM_SUBDIR,
    CyclicDependencyError,
    PkgConfig,
    PkgConfigDependencies,
    PkgConfigError,
    ResolvedDependencies,
    apply_to_env,
    build_search_path,
    cfg_path,
    check_single_format,
    find_executable,
    main,
    output_path,
    remove_generated_pc,
    resolve,
    synthesize_cfg_module,
    template_path,
    write_pc_from_template,
    write_shims,
)

#: Absolute path to the root of this repository.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: Absolute path to the repository's static shim directory.
_STATIC_SHIM_DIR = os.path.join(_REPO_ROOT, "python", "lsst", "sconsUtils", "pkgconfig_shims")


def _python_has_numpy() -> bool:
    """Return whether the ``python`` on ``PATH`` can import numpy, which is
    what `write_shims` needs to generate ``numpy.pc``."""
    try:
        return subprocess.run(["python", "-c", "import numpy"], capture_output=True).returncode == 0
    except OSError:
        return False


def _find_executable() -> str | None:
    """Return the pkg-config implementation `PkgConfig` runs by default, or
    `None` if there is none."""
    try:
        return find_executable()
    except PkgConfigError:
        return None


#: The pkg-config implementation found on ``PATH``, or `None`.
_EXECUTABLE = _find_executable()


def _pkg_config_executables() -> list[str]:
    """Return every distinct pkg-config implementation available: the one
    `PkgConfig` runs by default and any other ``pkgconf`` or ``pkg-config``
    on ``PATH`` or in ``/usr/bin``, which may be a different implementation
    or version."""
    executables = []
    seen = set()
    candidates = [_EXECUTABLE]
    for name in ("pkgconf", "pkg-config"):
        candidates += [shutil.which(name), os.path.join("/usr/bin", name)]
    for candidate in candidates:
        if candidate is None or not os.access(candidate, os.X_OK):
            continue
        resolved = os.path.realpath(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        executables.append(candidate)
    return executables


def write_stub_python(directory: str, script: str) -> None:
    """Write an executable ``<directory>/python`` shell script that runs
    `script`, to stand in for the ``python`` on ``PATH``."""
    path = os.path.join(directory, "python")
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + script + "\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


def write_pc(directory: str, name: str, body: str) -> str:
    """Write ``<directory>/<name>.pc`` with ``body`` and return its path."""
    path = os.path.join(directory, f"{name}.pc")
    with open(path, "w") as f:
        f.write(body)
    return path


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class SearchPathTestCase(unittest.TestCase):
    """Tests for `build_search_path`."""

    def test_order(self):
        with (
            tempfile.TemporaryDirectory() as root,
            tempfile.TemporaryDirectory() as foo_dir,
            tempfile.TemporaryDirectory() as bar_dir,
            tempfile.TemporaryDirectory() as shim_dir,
            mock.patch.object(pkgconfig, "static_shim_dir", return_value=shim_dir),
        ):
            os.makedirs(os.path.join(root, "lib", "pkgconfig"))
            os.makedirs(os.path.join(foo_dir, "lib", "pkgconfig"))
            # bar_dir deliberately has no lib/pkgconfig subdirectory.

            environ = {
                "FOO_DIR": foo_dir,
                "BAR_DIR": bar_dir,
                "PKG_CONFIG_PATH": "/x:/y",
            }
            path = build_search_path(root, environ)
            self.assertEqual(
                path,
                [
                    os.path.join(root, "lib", "pkgconfig"),
                    os.path.join(foo_dir, "lib", "pkgconfig"),
                    shim_dir,
                    os.path.join(root, GENERATED_SHIM_SUBDIR),
                    "/x",
                    "/y",
                ],
            )

    def test_missing_static_shims_are_skipped(self):
        with (
            tempfile.TemporaryDirectory() as root,
            mock.patch.object(pkgconfig, "static_shim_dir", return_value=None),
        ):
            path = build_search_path(root, {})
            self.assertEqual(
                path,
                [os.path.join(root, "lib", "pkgconfig"), os.path.join(root, GENERATED_SHIM_SUBDIR)],
            )

    def test_dir_extra_is_ignored(self):
        with (
            tempfile.TemporaryDirectory() as root,
            tempfile.TemporaryDirectory() as foo_dir_extra,
        ):
            # Create the lib/pkgconfig subdirectory so that, if the
            # `_EXTRA` guard were removed, `os.path.isdir` would not be
            # the thing hiding the bug: the entry would actually appear.
            os.makedirs(os.path.join(foo_dir_extra, "lib", "pkgconfig"))
            environ = {
                "FOO_DIR_EXTRA": foo_dir_extra,
            }
            path = build_search_path(root, environ)
            for entry in path:
                self.assertNotIn(foo_dir_extra, entry)

    def test_deduplicates_preserving_first_occurrence(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "lib", "pkgconfig"))
            # FOO_DIR happens to point at the build root itself, so
            # <FOO_DIR>/lib/pkgconfig duplicates <build root>/lib/pkgconfig.
            environ = {
                "FOO_DIR": root,
            }
            path = build_search_path(root, environ)
            self.assertEqual(path.count(os.path.join(root, "lib", "pkgconfig")), 1)
            self.assertEqual(path[0], os.path.join(root, "lib", "pkgconfig"))


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class PkgConfigRunnerTestCase(unittest.TestCase):
    """Tests for `PkgConfig`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.d = self._tmpdir.name
        self.addCleanup(self._tmpdir.cleanup)

    def test_exists_and_modversion(self):
        write_pc(self.d, "alpha", "Name: alpha\nDescription: x\nVersion: 1.2\nCflags:\nLibs:\n")
        pc = PkgConfig([self.d], conda_prefix="/opt/conda")
        self.assertTrue(pc.exists("alpha"))
        self.assertFalse(pc.exists("missing"))
        self.assertEqual(pc.modversion("alpha"), "1.2")

    def test_variable_none_when_unset(self):
        write_pc(self.d, "alpha", "Name: alpha\nDescription: x\nVersion: 1.2\nCflags:\nLibs:\n")
        pc = PkgConfig([self.d], conda_prefix="/opt/conda")
        self.assertIsNone(pc.variable("alpha", "lsst_build_requires"))

    def test_conda_prefix_define_variable(self):
        write_pc(
            self.d,
            "beta",
            "Name: beta\nDescription: x\nVersion: 0\nCflags: -I${conda_prefix}/include/beta\nLibs:\n",
        )
        pc = PkgConfig([self.d], conda_prefix="/opt/conda")
        self.assertEqual(pc.run("--cflags-only-I", "beta").split(), ["-I/opt/conda/include/beta"])

    def test_run_failure_raises(self):
        pc = PkgConfig([self.d], conda_prefix="/opt/conda")
        with self.assertRaises(PkgConfigError) as cm:
            pc.run("--cflags", "missing")
        # The stderr of both pkgconf and pkg-config 0.29.2 for a missing
        # module includes this sentence; assert on it so the exception
        # message is confirmed to carry the actual stderr, not just the
        # echoed arguments.
        self.assertIn("was not found in the pkg-config search path", str(cm.exception))
        self.assertIn(os.path.basename(pc.executable), str(cm.exception))

    def test_no_conda_prefix_fails(self):
        with self.assertRaises(PkgConfigError):
            PkgConfig([self.d], conda_prefix=None)

    def test_no_executable_on_path_fails(self):
        with mock.patch.dict(os.environ, {"PATH": self.d}), self.assertRaises(PkgConfigError) as cm:
            os.environ.pop("PKG_CONFIG", None)
            PkgConfig([self.d], conda_prefix="/opt/conda")
        self.assertIn("neither pkgconf nor pkg-config was found on PATH", str(cm.exception))

    def test_requires_skips_blank_lines(self):
        pc = PkgConfig([self.d], conda_prefix="/opt/conda")
        with mock.patch.object(pc, "run", return_value="\nalpha >= 1.0\n\nbeta\n"):
            self.assertEqual(pc.requires("top"), ["alpha", "beta"])


class FindExecutableTestCase(unittest.TestCase):
    """Tests for `find_executable`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.first = os.path.join(self._tmpdir.name, "first")
        self.second = os.path.join(self._tmpdir.name, "second")
        os.makedirs(self.first)
        os.makedirs(self.second)

    def _stub(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def _path(self, *directories):
        return {"PATH": os.pathsep.join(directories)}

    def test_pkgconf_is_preferred_within_a_directory(self):
        pkgconf = self._stub(self.first, "pkgconf")
        self._stub(self.first, "pkg-config")
        self.assertEqual(find_executable(self._path(self.first)), pkgconf)

    def test_pkg_config_alone_is_used(self):
        pkg_config = self._stub(self.first, "pkg-config")
        self.assertEqual(find_executable(self._path(self.first)), pkg_config)

    def test_earlier_directory_wins(self):
        # e.g. a conda pkg-config is used over a system pkgconf.
        pkg_config = self._stub(self.first, "pkg-config")
        self._stub(self.second, "pkgconf")
        self.assertEqual(find_executable(self._path(self.first, self.second)), pkg_config)

    def test_pkg_config_variable(self):
        self._stub(self.first, "pkgconf")
        chosen = self._stub(self.second, "my-pkg-config")
        environ = dict(self._path(self.first, self.second), PKG_CONFIG="my-pkg-config")
        self.assertEqual(find_executable(environ), chosen)
        environ["PKG_CONFIG"] = chosen
        self.assertEqual(find_executable(environ), chosen)

    def test_missing_pkg_config_variable_fails(self):
        self._stub(self.first, "pkgconf")
        environ = dict(self._path(self.first), PKG_CONFIG="absent")
        with self.assertRaises(PkgConfigError) as cm:
            find_executable(environ)
        self.assertIn("PKG_CONFIG=absent", str(cm.exception))

    def test_nothing_found_fails(self):
        with self.assertRaises(PkgConfigError):
            find_executable(self._path(self.first))


@unittest.skipUnless(_pkg_config_executables(), "no pkg-config implementation is available")
class PresentTestCase(unittest.TestCase):
    """Tests for `PkgConfig.present`, under every available pkg-config
    implementation (pkg-config and pkgconf behave differently for a module
    whose ``Requires`` are missing)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.d = self._tmpdir.name
        self.addCleanup(self._tmpdir.cleanup)
        write_pc(
            self.d,
            "lsst_broken",
            "Name: lsst_broken\nDescription: x\nVersion: 1.0\nRequires: lsst_gone\nCflags:\nLibs:\n",
        )
        write_pc(self.d, "lsst_fine", "Name: lsst_fine\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n")

    def test_broken_is_present_but_does_not_exist(self):
        for executable in _pkg_config_executables():
            with self.subTest(executable=executable):
                pc = PkgConfig([self.d], conda_prefix="/opt/conda", executable=executable)
                self.assertFalse(pc.exists("lsst_broken"))
                self.assertTrue(pc.present("lsst_broken"))
                self.assertTrue(pc.present("lsst_fine"))
                self.assertFalse(pc.present("lsst_absent"))
                with self.assertRaises(PkgConfigError) as cm:
                    synthesize_cfg_module("broken", pc, "/opt/conda")
                self.assertIn("lsst_gone", str(cm.exception))

    def test_default_search_path_is_searched(self):
        # PKG_CONFIG_LIBDIR replaces pkg-config's compiled-in default path.
        with mock.patch.dict(os.environ, {"PKG_CONFIG_LIBDIR": self.d}):
            for executable in _pkg_config_executables():
                with self.subTest(executable=executable):
                    pc = PkgConfig([], conda_prefix="/opt/conda", executable=executable)
                    self.assertTrue(pc.exists("lsst_fine"))
                    self.assertTrue(pc.present("lsst_broken"))
                    self.assertFalse(pc.present("lsst_absent"))

    def test_compiled_in_default_path_is_searched(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("PKG_CONFIG_LIBDIR", None)
            for executable in _pkg_config_executables():
                with self.subTest(executable=executable):
                    pc_path = subprocess.run(
                        [executable, "--variable=pc_path", "pkg-config"], capture_output=True, text=True
                    ).stdout.strip()
                    found = [
                        os.path.basename(path)[: -len(".pc")]
                        for directory in pc_path.split(os.pathsep)
                        if directory
                        for path in sorted(glob.glob(os.path.join(directory, "*.pc")))
                    ]
                    if not found:
                        self.skipTest(f"{executable} has no .pc files on its default path")
                    pc = PkgConfig([], conda_prefix="/opt/conda", executable=executable)
                    self.assertTrue(pc.present(found[0]))


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class ClosureTestCase(unittest.TestCase):
    """Tests for `PkgConfig.closure` and `PkgConfig.requires`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.d = self._tmpdir.name
        self.addCleanup(self._tmpdir.cleanup)
        # top -> mid -> leaf ; top -> leaf (leaf reachable by two paths,
        # must appear only once in the closure) ; side is independent.
        write_pc(self.d, "leaf", "Name: leaf\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n")
        write_pc(
            self.d,
            "mid",
            "Name: mid\nDescription: x\nVersion: 1.0\nRequires: leaf\nCflags:\nLibs:\n",
        )
        write_pc(
            self.d,
            "top",
            "Name: top\nDescription: x\nVersion: 1.0\nRequires: mid, leaf\nCflags:\nLibs:\n",
        )
        write_pc(self.d, "side", "Name: side\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n")
        # a -> b -> a is a cycle.
        write_pc(self.d, "a", "Name: a\nDescription: x\nVersion: 1.0\nRequires: b\nCflags:\nLibs:\n")
        write_pc(self.d, "b", "Name: b\nDescription: x\nVersion: 1.0\nRequires: a\nCflags:\nLibs:\n")
        self.pc = PkgConfig([self.d], conda_prefix="/opt/conda")

    def test_closure_order(self):
        self.assertEqual(self.pc.closure(["top", "side"]), ["top", "mid", "leaf", "side"])

    def test_cycle_detected(self):
        # Not every implementation answers queries about a module on a
        # cycle (see test_real_cycle_fails), so stub out requires().
        graph = {"top": ["a"], "a": ["b"], "b": ["c", "a"], "c": []}
        with (
            mock.patch.object(self.pc, "requires", side_effect=graph.__getitem__),
            self.assertRaises(CyclicDependencyError) as cm,
        ):
            self.pc.closure(["top"])
        self.assertEqual(str(cm.exception), "a -> b -> a")

    def test_real_cycle_fails(self):
        # pkg-config 0.29 and pkgconf 1 and 3 report the requirements of a
        # module on a cycle, so closure() finds the cycle; pkgconf 2 refuses
        # every query about such a module.  Either way it is an error.
        with self.assertRaises(PkgConfigError) as cm:
            self.pc.closure(["a"])
        self.assertIn("a", str(cm.exception))


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class FlagQueryTestCase(unittest.TestCase):
    """Tests for the ``*_only_*`` flag query methods on `PkgConfig`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.d = self._tmpdir.name
        self.addCleanup(self._tmpdir.cleanup)
        write_pc(
            self.d,
            "leaf",
            "Name: leaf\nDescription: x\nVersion: 1.0\nCflags: -I/inc/leaf\nLibs: -L/lib/leaf -lleaf\n",
        )
        write_pc(
            self.d,
            "top",
            "Name: top\nDescription: x\nVersion: 1.0\nRequires: leaf\n"
            "Cflags: -I/inc/top -DTOP\n"
            "Libs: -L/lib/top -ltop -Wl,-rpath,/lib/top\n",
        )
        self.pc = PkgConfig([self.d], conda_prefix="/opt/conda")

    def test_split_queries(self):
        self.assertEqual(self.pc.cflags_only_I(["top"]), ["/inc/top", "/inc/leaf"])
        self.assertEqual(self.pc.cflags_only_other(["top"]), ["-DTOP"])
        self.assertEqual(self.pc.libs_only_L(["top"]), ["/lib/top", "/lib/leaf"])
        self.assertEqual(self.pc.libs_only_l(["top"]), ["top", "leaf"])
        self.assertEqual(self.pc.libs_only_other(["top"]), ["-Wl,-rpath,/lib/top"])

    def test_bare_prefix_is_dropped(self):
        # A bare -I or -L, e.g. from an empty variable, must not become ""
        # (realpath("") is the cwd).  A literal "-L -lbare" would not do
        # here: pkgconf 3 reads it as the single argument "-L-lbare".
        write_pc(
            self.d,
            "bare",
            "empty=\nName: bare\nDescription: x\nVersion: 1.0\n"
            "Cflags: -I/inc/bare -I${empty}\nLibs: -L/lib/bare -L${empty} -lbare\n",
        )
        self.assertEqual(self.pc.cflags_only_I(["bare"]), ["/inc/bare"])
        self.assertEqual(self.pc.libs_only_L(["bare"]), ["/lib/bare"])
        self.assertEqual(self.pc.libs_only_l(["bare"]), ["bare"])

    def test_isystem_is_not_an_include_dir(self):
        # pkg-config 0.29 reports -isystem in --cflags-only-I and pkgconf in
        # --cflags-only-other; either way it must not be read as -Isystem.
        write_pc(
            self.d,
            "sys",
            "Name: sys\nDescription: x\nVersion: 1.0\nRequires: leaf\n"
            "Cflags: -DSYS -isystem /sys/a -I/inc/sys\nLibs:\n",
        )
        for executable in _pkg_config_executables():
            with self.subTest(executable=executable):
                pc = PkgConfig([self.d], conda_prefix="/opt/conda", executable=executable)
                self.assertEqual(pc.cflags_only_I(["sys"]), ["/inc/sys", "/inc/leaf"])
                self.assertEqual(pc.cflags_only_other(["sys"]), ["-DSYS", "-isystem", "/sys/a"])

    def test_empty_modules_returns_empty_without_invoking(self):
        self.assertEqual(self.pc.cflags_only_I([]), [])
        self.assertEqual(self.pc.cflags_only_other([]), [])
        self.assertEqual(self.pc.libs_only_L([]), [])
        self.assertEqual(self.pc.libs_only_l([]), [])
        self.assertEqual(self.pc.libs_only_other([]), [])


class ResolveFixture:
    """Mixin providing a small tree of ``.pc`` files for `resolve` tests.

    ``lsst_prim`` requires ``lsst_dep`` and ``eigen3`` and lists
    ``boost_test`` and ``pybind11`` as build requirements.
    """

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        # Resolve the temporary directory itself so that the only
        # difference between raw and realpath'd paths below is the
        # deliberate `/../` detour, not e.g. a symlinked /tmp.
        root = os.path.realpath(self._tmpdir.name)
        pcdir = os.path.join(root, "pkgconfig")
        self.conda = os.path.join(root, "conda")
        self.prim_inc = os.path.join(root, "prim", "include")
        # Written with a detour that pkg-config does not normalize.
        self.dep_inc_raw = os.path.join(root, "dep", "..", "dep", "include")
        self.dep_inc = os.path.join(root, "dep", "include")
        self.prim_inc_file = os.path.join(root, "prim", "doc", "prim.inc")
        self.dep_tag = os.path.join(root, "dep", "doc", "dep.tag")
        self.prim_tag = os.path.join(root, "prim", "doc", "prim.tag")
        for directory in (
            pcdir,
            os.path.join(self.conda, "include", "eigen3"),
            self.prim_inc,
            self.dep_inc,
        ):
            os.makedirs(directory)

        write_pc(
            pcdir,
            "lsst_prim",
            f"includedir={self.prim_inc}\n"
            "lsst_build_requires=boost_test pybind11\n"
            f"doxygen_tag={self.prim_tag}\n"
            f"doxygen_include={self.prim_inc_file}\n"
            "\n"
            "Name: lsst_prim\nDescription: x\nVersion: 1.0\n"
            "Requires: lsst_dep eigen3\n"
            "Cflags: -I${includedir}\n"
            "Libs: -lprim\n",
        )
        write_pc(
            pcdir,
            "lsst_dep",
            f"includedir={self.dep_inc_raw}\n"
            f"doxygen_tag={self.dep_tag}\n"
            "lsst_test_libs=-lboost_unit_test_framework -ldep_test\n"
            "\n"
            "Name: lsst_dep\nDescription: x\nVersion: 2.0\n"
            "Cflags: -I${includedir}\n"
            "Libs: -ldep\n",
        )
        write_pc(
            pcdir,
            "eigen3",
            f"Name: eigen3\nDescription: x\nVersion: 3.4\nCflags: -I{self.conda}/include/eigen3\nLibs:\n",
        )
        write_pc(
            pcdir,
            "boost_test",
            "lsst_test_libs=-lboost_unit_test_framework\n"
            "\n"
            f"Name: boost_test\nDescription: x\nVersion: 1.86\nCflags: -I{self.conda}/include\nLibs:\n",
        )
        write_pc(
            pcdir,
            "pybind11",
            "lsst_python_libs=-lpython_extra\n"
            "\n"
            f"Name: pybind11\nDescription: x\nVersion: 2.13\nCflags: -I{self.conda}/include\nLibs:\n",
        )
        write_pc(
            pcdir,
            "lsst_prim2",
            "lsst_build_requires=nonexistent_mod\n"
            "\n"
            "Name: lsst_prim2\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n",
        )
        self.pcdir = pcdir
        self.pc = PkgConfig([pcdir], conda_prefix=self.conda)


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class ResolveTestCase(ResolveFixture, unittest.TestCase):
    """Tests for `resolve`."""

    def test_modules_and_versions(self):
        r = resolve("prim", self.pc, self.conda)
        self.assertEqual(r.modules, ["lsst_prim", "lsst_dep", "eigen3", "boost_test", "pybind11"])
        self.assertEqual(set(r.versions), {"prim", "dep", "eigen3", "boost_test", "pybind11"})
        self.assertEqual(r.versions["dep"], "2.0")
        self.assertEqual(r.versions["eigen3"], "3.4")

    def test_include_routing(self):
        r = resolve("prim", self.pc, self.conda)
        # Guard: the detour really is there, so the assertion below fails
        # unless realpath normalization is applied.
        self.assertNotEqual(self.dep_inc_raw, os.path.realpath(self.dep_inc_raw))
        self.assertEqual(r.cpppath, [os.path.realpath(self.prim_inc), os.path.realpath(self.dep_inc_raw)])
        # <conda>/include is claimed by both boost_test and pybind11 but
        # must appear exactly once.
        self.assertEqual(
            r.xcpppath,
            [
                os.path.realpath(os.path.join(self.conda, "include", "eigen3")),
                os.path.realpath(os.path.join(self.conda, "include")),
            ],
        )

    def test_conda_include_always_external(self):
        # Even if an lsst_* module claims <conda>/include as its includedir
        # (the container case), it must still route to xcpppath.
        pcdir = os.path.join(os.path.dirname(self.conda), "pkgconfig")
        write_pc(
            pcdir,
            "lsst_inst",
            f"includedir={self.conda}/include\n"
            "\n"
            "Name: lsst_inst\nDescription: x\nVersion: 1.0\n"
            "Cflags: -I${includedir}\nLibs: -linst\n",
        )
        r = resolve("inst", self.pc, self.conda)
        self.assertEqual(r.cpppath, [])
        self.assertEqual(r.xcpppath, [os.path.realpath(os.path.join(self.conda, "include"))])

    def test_lib_categories(self):
        r = resolve("prim", self.pc, self.conda)
        self.assertEqual(r.libs["main"], ["prim", "dep"])
        # boost_unit_test_framework is declared by both
        # lsst_dep and boost_test, and appears once, in first-seen order.
        self.assertEqual(r.libs["test"], ["boost_unit_test_framework", "dep_test"])
        self.assertEqual(r.libs["python"], ["python_extra"])

    def test_doxygen(self):
        r = resolve("prim", self.pc, self.conda)
        # The primary's own tag is excluded.
        self.assertEqual(r.doxygen["tags"], [self.dep_tag])
        self.assertEqual(r.doxygen["includes"], [self.prim_inc_file])

    def test_missing_build_require_names_module(self):
        with self.assertRaises(PkgConfigError) as cm:
            resolve("prim2", self.pc, self.conda)
        self.assertIn("nonexistent_mod", str(cm.exception))

    def test_missing_primary_names_module(self):
        with self.assertRaises(PkgConfigError) as cm:
            resolve("absent", self.pc, self.conda)
        self.assertIn("lsst_absent", str(cm.exception))

    def test_without_build_requires(self):
        r = resolve("prim", self.pc, self.conda, include_build_requires=False)
        self.assertEqual(r.modules, ["lsst_prim", "lsst_dep", "eigen3"])
        self.assertEqual(r.libs["python"], [])
        # lsst_dep still contributes its test libraries.
        self.assertEqual(r.libs["test"], ["boost_unit_test_framework", "dep_test"])
        self.assertEqual(r.xcpppath, [os.path.realpath(os.path.join(self.conda, "include", "eigen3"))])

    def test_missing_requires_of_primary_is_named(self):
        write_pc(
            self.pcdir,
            "lsst_needy",
            "Name: lsst_needy\nDescription: x\nVersion: 1.0\nRequires: lsst_gone\nCflags:\nLibs:\n",
        )
        with self.assertRaises(PkgConfigError) as cm:
            resolve("needy", self.pc, self.conda)
        self.assertIn("lsst_needy", str(cm.exception))
        self.assertIn("lsst_gone", str(cm.exception))

    def test_missing_requires_of_build_require_is_named(self):
        write_pc(
            self.pcdir,
            "lsst_prim3",
            "lsst_build_requires=needy_tool\n"
            "\n"
            "Name: lsst_prim3\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n",
        )
        write_pc(
            self.pcdir,
            "needy_tool",
            "Name: needy_tool\nDescription: x\nVersion: 1.0\nRequires: gone_tool\nCflags:\nLibs:\n",
        )
        with self.assertRaises(PkgConfigError) as cm:
            resolve("prim3", self.pc, self.conda)
        self.assertIn("needy_tool", str(cm.exception))
        self.assertIn("gone_tool", str(cm.exception))

    def test_options_with_separate_arguments_are_kept_together(self):
        # -DA comes first because pkg-config 0.29 moves it ahead of every
        # -isystem in --cflags, whereas pkgconf keeps the written order.
        write_pc(
            self.pcdir,
            "lsst_fw",
            "Name: lsst_fw\nDescription: x\nVersion: 1.0\nRequires: lsst_fwdep\n"
            "Cflags: -DA -isystem /a\nLibs: -framework Accelerate -framework CoreFoundation\n",
        )
        write_pc(
            self.pcdir,
            "lsst_fwdep",
            "Name: lsst_fwdep\nDescription: x\nVersion: 1.0\n"
            "Cflags: -isystem /b\nLibs: -framework Accelerate -Wl,-z,defs\n",
        )
        r = resolve("fw", self.pc, self.conda)
        self.assertEqual(r.ccflags, ["-DA", ("-isystem", "/a"), ("-isystem", "/b")])
        self.assertEqual(
            r.linkflags,
            [
                ("-framework", "Accelerate"),
                ("-framework", "CoreFoundation"),
                ("-framework", "Accelerate"),
                "-Wl,-z,defs",
            ],
        )
        env = make_cfg_env()
        apply_to_env(env, r)
        self.assertEqual(env.subst("$CCFLAGS"), "-DA -isystem /a -isystem /b")
        self.assertEqual(
            env.subst("$LINKFLAGS"), "-framework Accelerate -framework CoreFoundation -Wl,-z,defs"
        )

    def test_trailing_option_is_kept(self):
        self.assertEqual(pkgconfig._group_flags(["-DA", "-isystem"]), ["-DA", "-isystem"])

    def test_queries_are_cached(self):
        resolve("prim", self.pc, self.conda)
        with mock.patch.object(pkgconfig.subprocess, "run", wraps=subprocess.run) as run:
            resolve("prim", self.pc, self.conda)
            self.assertEqual(run.call_count, 0)
            # lsst_dep was already queried as part of lsst_prim's closure,
            # so only the queries over the new module set are run.
            synthesize_cfg_module("dep", self.pc, self.conda)
        queries = [call.args[0][2] for call in run.call_args_list]
        self.assertTrue(queries)
        for query in queries:
            self.assertNotIn(query.split("=")[0], ("--modversion", "--variable", "--print-requires"))


def make_cfg_env() -> SCons.Environment.Environment:
    """Return an environment initialized the way `configure` initializes
    one before running the ``.cfg`` path."""
    env = SCons.Environment.Environment(tools=[])
    env["CPPPATH"] = []
    env["XCPPPATH"] = []
    env["LIBPATH"] = []
    env.libs = {"main": [], "python": [], "test": []}
    env.doxygen = {"tags": [], "includes": []}
    return env


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class SynthesizeTestCase(ResolveFixture, unittest.TestCase):
    """Tests for `synthesize_cfg_module` and `SyntheticConfiguration`."""

    def setUp(self):
        super().setUp()
        self.mod = synthesize_cfg_module("prim", self.pc, self.conda)

    def test_module_shape(self):
        mod = self.mod
        self.assertEqual(mod.dependencies, {})
        self.assertEqual(mod.config.name, "prim")
        self.assertEqual(mod.config.version, self.pc.modversion("lsst_prim"))
        # Stored pre-reversed, as PackageTree.configure reverses them.
        self.assertEqual(mod.config.libs["main"], ["dep", "prim"])
        # Build requirements of a dependency are excluded.
        self.assertEqual(mod.config.libs["python"], [])
        self.assertEqual(mod.config.libs["test"], ["dep_test", "boost_unit_test_framework"])
        self.assertEqual(
            mod.config.paths,
            {
                "CPPPATH": [os.path.realpath(self.prim_inc), os.path.realpath(self.dep_inc)],
                "XCPPPATH": [os.path.realpath(os.path.join(self.conda, "include", "eigen3"))],
                "LIBPATH": [],
            },
        )
        # Unlike resolve(), the package's own tag file is included.
        self.assertEqual(
            mod.config.doxygen, {"tags": [self.prim_tag, self.dep_tag], "includes": [self.prim_inc_file]}
        )
        self.assertEqual(mod.config.provides, {"headers": (), "libs": ("prim", "dep")})
        # The rest of the closure, which PackageTree still lists.
        self.assertEqual(mod.provided, {"dep": "2.0", "eigen3": "3.4"})

    def test_configure_applies_and_reversal_restores_order(self):
        env = make_cfg_env()
        env["CPPPATH"] = ["/already"]
        # A library already contributed by another package is not repeated.
        env.libs["main"].append("dep")
        conf = types.SimpleNamespace(env=env)
        self.assertTrue(self.mod.config.configure(conf, packages={}, build=False))
        self.assertEqual(
            env["CPPPATH"], [os.path.realpath(self.prim_inc), os.path.realpath(self.dep_inc), "/already"]
        )
        self.assertEqual(env["XCPPPATH"], [os.path.realpath(os.path.join(self.conda, "include", "eigen3"))])
        self.assertEqual(
            env.doxygen, {"tags": [self.prim_tag, self.dep_tag], "includes": [self.prim_inc_file]}
        )
        for target in env.libs:  # what PackageTree.configure does
            env.libs[target].reverse()
        self.assertEqual(env.libs["main"], ["prim", "dep"])
        self.assertEqual(env.libs["test"], ["boost_unit_test_framework", "dep_test"])
        # The configuration's own lists are left untouched.
        self.assertEqual(self.mod.config.libs["main"], ["dep", "prim"])

    def test_configure_does_not_repeat_doxygen_files(self):
        # Two synthesized closures sharing lsst_dep must not add its tag
        # file twice.
        env = make_cfg_env()
        conf = types.SimpleNamespace(env=env)
        self.assertTrue(self.mod.config.configure(conf, packages={}, build=False))
        self.assertTrue(synthesize_cfg_module("dep", self.pc, self.conda).config.configure(conf, {}, False))
        self.assertEqual(
            env.doxygen, {"tags": [self.prim_tag, self.dep_tag], "includes": [self.prim_inc_file]}
        )

    def test_configure_adds_new_target(self):
        env = make_cfg_env()
        del env.libs["test"]
        conf = types.SimpleNamespace(env=env)
        self.assertTrue(self.mod.config.configure(conf, packages={}, build=False))
        self.assertEqual(env.libs["test"], ["dep_test", "boost_unit_test_framework"])
        # The environment gets its own copy of the library list.
        self.assertIsNot(env.libs["test"], self.mod.config.libs["test"])

    def test_configure_build_adds_includes_not_tags(self):
        env = make_cfg_env()
        conf = types.SimpleNamespace(env=env)
        self.assertTrue(self.mod.config.configure(conf, packages={}, build=True))
        self.assertEqual(env.doxygen, {"tags": [], "includes": [self.prim_inc_file]})

    def test_configure_appends_flags(self):
        write_pc(
            self.pcdir,
            "lsst_flagged",
            "Name: lsst_flagged\nDescription: x\nVersion: 3.0\n"
            "Cflags: -DFLAGGED\nLibs: -L/lib/flagged -lflagged -Wl,-z,defs\n",
        )
        mod = synthesize_cfg_module("flagged", self.pc, self.conda)
        self.assertEqual(mod.config.version, "3.0")
        env = make_cfg_env()
        env["CCFLAGS"] = ["-DFLAGGED"]
        conf = types.SimpleNamespace(env=env)
        self.assertTrue(mod.config.configure(conf, packages={}, build=False))
        self.assertEqual(env["CCFLAGS"], ["-DFLAGGED"])
        self.assertEqual(env["LINKFLAGS"], ["-Wl,-z,defs"])
        self.assertEqual(env["LIBPATH"], ["/lib/flagged"])
        self.assertEqual(env.libs["main"], ["flagged"])

    def test_configure_does_not_merge_multi_token_flags(self):
        # Two dependencies each linking a framework must neither repeat it
        # nor lose a -framework option to de-duplication.
        for name, framework in (("fw1", "Accelerate"), ("fw2", "CoreFoundation")):
            write_pc(
                self.pcdir,
                f"lsst_{name}",
                f"Name: lsst_{name}\nDescription: x\nVersion: 1.0\n"
                f"Cflags:\nLibs: -framework Accelerate -framework {framework}\n",
            )
        env = make_cfg_env()
        conf = types.SimpleNamespace(env=env)
        for name in ("fw1", "fw2"):
            mod = synthesize_cfg_module(name, self.pc, self.conda)
            self.assertTrue(mod.config.configure(conf, packages={}, build=False))
        self.assertEqual(env.subst("$LINKFLAGS"), "-framework Accelerate -framework CoreFoundation")

    def test_missing_module_raises(self):
        with self.assertRaises(PkgConfigError):
            synthesize_cfg_module("absent", self.pc, self.conda)

    def test_broken_requires_is_present_and_named(self):
        write_pc(
            self.pcdir,
            "lsst_broken",
            "Name: lsst_broken\nDescription: x\nVersion: 1.0\nRequires: lsst_gone\nCflags:\nLibs:\n",
        )
        # A broken module is present but does not "exist" to pkg-config.
        self.assertFalse(self.pc.exists("lsst_broken"))
        self.assertTrue(self.pc.present("lsst_broken"))
        self.assertFalse(self.pc.present("lsst_absent"))
        with self.assertRaises(PkgConfigError) as cm:
            synthesize_cfg_module("broken", self.pc, self.conda)
        self.assertIn("lsst_gone", str(cm.exception))


class TemplateTestCase(unittest.TestCase):
    """Tests for template discovery and `.pc` generation."""

    def test_paths(self):
        self.assertEqual(template_path("/r", "afw"), "/r/lsst_afw.pc.in")
        self.assertEqual(cfg_path("/r", "afw"), "/r/ups/afw.cfg")
        self.assertEqual(output_path("/r", "afw"), "/r/lib/pkgconfig/lsst_afw.pc")

    def test_both_formats_is_error(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "ups"))
            with open(template_path(root, "afw"), "w") as f:
                f.write("Name: lsst_afw\n")
            with open(cfg_path(root, "afw"), "w") as f:
                f.write("")
            with self.assertRaises(PkgConfigError) as cm:
                check_single_format(root, "afw")
            self.assertIn("lsst_afw.pc.in", str(cm.exception))
            self.assertIn("afw.cfg", str(cm.exception))

    def test_neither_format_is_fine(self):
        with tempfile.TemporaryDirectory() as root:
            # Neither file exists; should not raise.
            check_single_format(root, "afw")

    def test_only_template_is_fine(self):
        with tempfile.TemporaryDirectory() as root:
            with open(template_path(root, "afw"), "w") as f:
                f.write("Name: lsst_afw\n")
            check_single_format(root, "afw")

    def test_only_cfg_is_fine(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "ups"))
            with open(cfg_path(root, "afw"), "w") as f:
                f.write("")
            check_single_format(root, "afw")

    @unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
    def test_write_substitutes_version_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            tmpl = os.path.join(root, "lsst_x.pc.in")
            out = os.path.join(root, "lib", "pkgconfig", "lsst_x.pc")
            with open(tmpl, "w") as f:
                f.write("Name: lsst_x\nDescription: d\nVersion: @VERSION@\nCflags:\nLibs:\n")

            self.assertTrue(write_pc_from_template(tmpl, out, "g1234+5"))
            with open(out) as f:
                self.assertIn("Version: g1234+5\n", f.read())

            mtime_after_first_write = os.path.getmtime(out)

            self.assertFalse(write_pc_from_template(tmpl, out, "g1234+5"))
            self.assertEqual(os.path.getmtime(out), mtime_after_first_write)

            # A new version rewrites the existing file.
            self.assertTrue(write_pc_from_template(tmpl, out, "g5678"))
            with open(out) as f:
                self.assertIn("Version: g5678\n", f.read())
            self.assertTrue(write_pc_from_template(tmpl, out, "g1234+5"))

            # And pkg-config reads it back correctly.
            self.assertEqual(
                PkgConfig([os.path.dirname(out)], "/c").modversion("lsst_x"),
                "g1234+5",
            )

    def test_unknown_version_is_written(self):
        with tempfile.TemporaryDirectory() as root:
            tmpl = os.path.join(root, "lsst_x.pc.in")
            out = os.path.join(root, "lib", "pkgconfig", "lsst_x.pc")
            with open(tmpl, "w") as f:
                f.write("Name: lsst_x\nDescription: d\nVersion: @VERSION@\nCflags:\nLibs:\n")

            self.assertTrue(write_pc_from_template(tmpl, out, "unknown"))
            with open(out) as f:
                self.assertIn("Version: unknown\n", f.read())

    def test_missing_token_fails(self):
        with tempfile.TemporaryDirectory() as root:
            tmpl = os.path.join(root, "lsst_x.pc.in")
            out = os.path.join(root, "lib", "pkgconfig", "lsst_x.pc")
            with open(tmpl, "w") as f:
                f.write("Name: lsst_x\nDescription: d\nVersion: 1\nCflags:\nLibs:\n")

            with self.assertRaises(PkgConfigError) as cm:
                write_pc_from_template(tmpl, out, "1")
            self.assertIn(tmpl, str(cm.exception))


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class ShimTestCase(unittest.TestCase):
    """Tests for `write_shims` and the console script `main`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.target = os.path.join(self._tmpdir.name, "shims")

    def _pkg_config(self, *args):
        """Run the real pkg-config implementation with no
        ``--define-variable``, so that a shim's own ``conda_prefix`` default
        is exercised."""
        env = dict(os.environ)
        env["PKG_CONFIG_PATH"] = self.target
        return subprocess.run(
            [_EXECUTABLE, *args], env=env, capture_output=True, text=True, check=True
        ).stdout

    def _cflags(self, module):
        return self._pkg_config("--cflags", module)

    def _libs(self, module):
        return self._pkg_config("--libs", module)

    def _variable(self, module, name):
        return self._pkg_config(f"--variable={name}", module).strip()

    def test_static_shims_resolve_from_copy(self):
        written = write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        for name in (
            "boost",
            "boost_test",
            "boost_timer",
            "boost_math",
            "boost_regex",
            "boost_filesystem",
            "boost_system",
            "boost_thread",
            "boost_program_options",
            "boost_serialization",
            "minuit2",
            "ndarray",
        ):
            self.assertIn(os.path.join(self.target, f"{name}.pc"), written)

        self.assertEqual(self._cflags("minuit2").split(), ["-I" + self.target + "/../../include/Minuit2"])
        # boost_test.pc itself has an empty Libs:, but it Requires: boost,
        # and pkg-config propagates a required module's Libs, so the
        # effective link line still carries boost's own -lpthread.
        self.assertEqual(self._libs("boost_test").strip(), "-lpthread")
        self.assertEqual(self._variable("boost_test", "lsst_test_libs"), "-lboost_unit_test_framework")
        self.assertEqual(self._libs("boost_math").split(), ["-lboost_math_c99", "-lpthread"])
        self.assertEqual(self._libs("boost").strip(), "-lpthread")

        # ndarray links both the double and single precision FFTW
        # libraries, as configs/fftw.cfg does.
        for name, libs in (("numpy", ""), ("eigen3", ""), ("fftw3", "-lfftw3"), ("fftw3f", "-lfftw3f")):
            write_pc(self.target, name, f"Name: {name}\nDescription: x\nVersion: 1\nCflags:\nLibs: {libs}\n")
        self.assertEqual(self._libs("ndarray").split(), ["-lpthread", "-lfftw3", "-lfftw3f"])

    @unittest.skipUnless(_python_has_numpy(), "the python on PATH cannot import numpy")
    def test_generated_numpy(self):
        written = write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        self.assertIn(os.path.join(self.target, "numpy.pc"), written)
        inc = (
            subprocess.check_output(["python", "-c", "import numpy; print(numpy.get_include())"])
            .decode()
            .strip()
        )
        self.assertEqual(PkgConfig([self.target], "/c").cflags_only_I(["numpy"]), [inc])

    @unittest.skipUnless(shutil.which("ast_link"), "ast_link is not available on PATH")
    @unittest.skipUnless(os.environ.get("CONDA_PREFIX"), "CONDA_PREFIX is not set")
    def test_generated_starlink_ast(self):
        written = write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        self.assertIn(os.path.join(self.target, "starlink_ast.pc"), written)
        conda_prefix = os.environ["CONDA_PREFIX"]
        self.assertEqual(
            PkgConfig([self.target], conda_prefix).cflags_only_I(["starlink_ast"]),
            [os.path.join(conda_prefix, "include", "star")],
        )

    def test_rewrite_leaves_unchanged_file_untouched(self):
        write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        boost_pc = os.path.join(self.target, "boost.pc")
        mtime_after_first_write = os.path.getmtime(boost_pc)

        write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        self.assertEqual(os.path.getmtime(boost_pc), mtime_after_first_write)

    def test_rewrite_replaces_changed_file(self):
        write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        boost_pc = os.path.join(self.target, "boost.pc")
        with open(boost_pc, "w") as f:
            f.write("stale\n")
        write_shims(self.target, static_dir=_STATIC_SHIM_DIR)
        with open(boost_pc) as f, open(os.path.join(_STATIC_SHIM_DIR, "boost.pc")) as g:
            self.assertEqual(f.read(), g.read())

    def test_static_shims_are_installed_with_the_module(self):
        # Wherever sconsUtils is installed from, with or without
        # SCONSUTILS_DIR, the static shims are found next to the module.
        with mock.patch.dict(os.environ):
            os.environ.pop("SCONSUTILS_DIR", None)
            self.assertEqual(
                pkgconfig.static_shim_dir(),
                os.path.join(os.path.dirname(os.path.abspath(pkgconfig.__file__)), "pkgconfig_shims"),
            )
            written = write_shims(self.target)
        self.assertIn(os.path.join(self.target, "boost.pc"), written)

    def _write_shims_with_stubs(self, python_script, ast_link_script=None):
        """Run `write_shims` with only stub ``python`` and (optionally)
        ``ast_link`` scripts on ``PATH``, and return what it skipped."""
        stub_dir = os.path.join(self._tmpdir.name, "bin")
        os.makedirs(stub_dir)
        write_stub_python(stub_dir, python_script)
        if ast_link_script is not None:
            path = os.path.join(stub_dir, "ast_link")
            with open(path, "w") as f:
                f.write(ast_link_script + "\n")
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        skipped = []
        with mock.patch.dict(os.environ, {"PATH": stub_dir + os.pathsep + "/bin" + os.pathsep + "/usr/bin"}):
            written = write_shims(self.target, static_dir=None, skipped=skipped)
        return written, skipped

    def test_unexpected_python_output_is_skipped(self):
        written, skipped = self._write_shims_with_stubs("echo 1.0")
        self.assertNotIn(os.path.join(self.target, "numpy.pc"), written)
        self.assertIn("unexpected output from the python on PATH", skipped[0])

    def test_failing_ast_link_is_skipped(self):
        written, skipped = self._write_shims_with_stubs("exit 1", "exit 1")
        self.assertNotIn(os.path.join(self.target, "starlink_ast.pc"), written)
        self.assertIn("starlink_ast.pc", skipped[1])
        self.assertIn("failed", skipped[1])

    def test_stub_ast_link(self):
        written, skipped = self._write_shims_with_stubs("exit 1", "echo -last -lerfa")
        shim = os.path.join(self.target, "starlink_ast.pc")
        self.assertIn(shim, written)
        self.assertEqual(len(skipped), 1)
        pc = PkgConfig([self.target], "/opt/conda")
        self.assertEqual(pc.cflags_only_I(["starlink_ast"]), ["/opt/conda/include/star"])
        self.assertEqual(pc.libs_only_l(["starlink_ast"]), ["ast", "erfa"])

    def test_no_static_dir_copies_nothing(self):
        # If the static shims are missing from the installation and no
        # static_dir is passed explicitly, nothing is copied.
        with mock.patch.object(pkgconfig, "static_shim_dir", return_value=None):
            written = write_shims(self.target, static_dir=None)
        self.assertFalse(os.path.exists(os.path.join(self.target, "boost.pc")))
        # numpy is still generated if it can be, since it does not depend
        # on static_dir.
        if _python_has_numpy():
            self.assertIn(os.path.join(self.target, "numpy.pc"), written)
        else:
            self.assertNotIn(os.path.join(self.target, "numpy.pc"), written)

    def test_skipped_generated_shims_are_reported(self):
        # A python that cannot import numpy, and no ast_link, on PATH.
        stub_dir = os.path.join(self._tmpdir.name, "bin")
        os.makedirs(stub_dir)
        write_stub_python(stub_dir, "exit 1")
        skipped = []
        with mock.patch.dict(os.environ, {"PATH": stub_dir}):
            written = write_shims(self.target, static_dir=_STATIC_SHIM_DIR, skipped=skipped)
        self.assertNotIn(os.path.join(self.target, "numpy.pc"), written)
        self.assertNotIn(os.path.join(self.target, "starlink_ast.pc"), written)
        self.assertEqual(len(skipped), 2)
        self.assertIn("numpy.pc", skipped[0])
        self.assertIn("numpy is not importable", skipped[0])
        self.assertIn("starlink_ast.pc", skipped[1])
        self.assertIn("ast_link was not found", skipped[1])

    def test_console_script(self):
        # As after a pip install: no SCONSUTILS_DIR, and a python that
        # cannot import numpy and no ast_link on PATH.
        stub_dir = os.path.join(self._tmpdir.name, "bin")
        os.makedirs(stub_dir)
        write_stub_python(stub_dir, "exit 1")
        with mock.patch.dict(os.environ, {"PATH": stub_dir}):
            os.environ.pop("SCONSUTILS_DIR", None)
            with (
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(main([self.target]), 0)
        self.assertTrue(os.path.exists(os.path.join(self.target, "boost.pc")))
        self.assertEqual(stdout.getvalue(), "")
        # Skipped shims are not an error, but are reported.
        self.assertIn("Not writing pkg-config shim numpy.pc: numpy is not importable", stderr.getvalue())
        self.assertIn("Not writing pkg-config shim starlink_ast.pc", stderr.getvalue())

    def test_console_script_without_static_shims_fails(self):
        with (
            mock.patch.object(pkgconfig, "static_shim_dir", return_value=None),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main([self.target]), 1)
        self.assertIn("static pkg-config shims are not installed", stderr.getvalue())
        self.assertFalse(os.path.exists(self.target))


def make_resolved() -> ResolvedDependencies:
    """Return a small `ResolvedDependencies` for environment tests."""
    return ResolvedDependencies(
        modules=["lsst_m"],
        cpppath=["/a"],
        xcpppath=["/b"],
        ccflags=["-DX"],
        libpath=["/l"],
        linkflags=["-Wl,-z"],
        libs={"main": ["m"], "python": [], "test": ["t"]},
        doxygen={"tags": [], "includes": []},
        versions={"m": "1"},
    )


class ApplyToEnvTestCase(unittest.TestCase):
    """Tests for `apply_to_env`."""

    def test_apply(self):
        env = SCons.Environment.Environment(tools=[])
        env["CPPPATH"] = ["/already"]
        env["XCPPPATH"] = []
        env["LIBPATH"] = []
        resolved = make_resolved()
        apply_to_env(env, resolved)
        self.assertEqual(env["CPPPATH"], ["/a", "/already"])
        self.assertEqual(env["XCPPPATH"], ["/b"])
        self.assertEqual(env["LIBPATH"], ["/l"])
        self.assertEqual(env["CCFLAGS"], ["-DX"])
        self.assertEqual(env["LINKFLAGS"], ["-Wl,-z"])
        self.assertEqual(env.libs, {"main": ["m"], "python": [], "test": ["t"]})
        self.assertEqual(env.doxygen, {"tags": [], "includes": []})
        # The environment gets its own copies of the library lists.
        env.libs["main"].append("extra")
        self.assertEqual(resolved.libs["main"], ["m"])


class PkgConfigDependenciesTestCase(unittest.TestCase):
    """Tests for `PkgConfigDependencies`."""

    def test_versions(self):
        resolved = make_resolved()
        d = PkgConfigDependencies("afw", resolved)
        self.assertEqual(d.name, "afw")
        self.assertIs(d.resolved, resolved)
        self.assertEqual(d.versions, {"m": "1"})

    def test_versions_exclude_package_itself(self):
        # As with PackageTree.versions, the package being built is not one
        # of its own dependencies.
        resolved = make_resolved()
        resolved.versions = {"m": "1", "base": "2", "eigen3": "3.4"}
        d = PkgConfigDependencies("m", resolved)
        self.assertEqual(d.versions, {"base": "2", "eigen3": "3.4"})
        self.assertEqual(resolved.versions, {"m": "1", "base": "2", "eigen3": "3.4"})


@unittest.skipUnless(_EXECUTABLE, "neither pkgconf nor pkg-config is available on PATH")
class PackageTreeFallbackTestCase(unittest.TestCase):
    """Tests for the pkg-config fallback of
    `lsst.sconsUtils.dependencies.PackageTree`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        tmp = os.path.realpath(self._tmpdir.name)
        self.root = os.path.join(tmp, "root")
        self.cfgdir = os.path.join(tmp, "ups")
        self.pcdir = os.path.join(tmp, "pkgconfig")
        self.conda = os.path.join(tmp, "conda")
        self.numpy_inc = os.path.join(tmp, "numpy", "include")
        stub_dir = os.path.join(tmp, "bin")
        for directory in (self.root, self.cfgdir, self.pcdir, self.conda, self.numpy_inc, stub_dir):
            os.makedirs(directory)
        # A converted package whose closure reaches numpy, which only has
        # a configure-time generated shim.
        write_pc(
            self.pcdir,
            "lsst_conv",
            "Name: lsst_conv\nDescription: x\nVersion: 1.0\nRequires: numpy\nCflags:\nLibs: -lconv\n",
        )
        # Stand in for a python that can import numpy, so this test does
        # not need numpy itself.
        write_stub_python(stub_dir, f"echo 1.99; echo {self.numpy_inc}")
        environ = {
            "PATH": stub_dir + os.pathsep + os.environ.get("PATH", ""),
            "PKG_CONFIG_PATH": self.pcdir,
            "CONDA_PREFIX": self.conda,
        }
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, environ))
        stack.enter_context(
            mock.patch.object(
                dependencies.SCons.Script, "Dir", lambda _: types.SimpleNamespace(abspath=self.root)
            )
        )
        stack.enter_context(mock.patch.object(state.env, "cfgPath", [self.cfgdir], create=True))
        stack.enter_context(mock.patch.object(state.log, "traceback", False))
        self.stdout = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def _make_tree(self):
        """Return a `PackageTree` with no packages loaded yet."""
        tree = dependencies.PackageTree("prim", noCfgFile=True)
        tree._current = set()
        return tree

    def test_fallback_writes_generated_shims(self):
        tree = self._make_tree()
        module = tree._tryImport("conv")
        self.assertIsNotNone(module)
        self.assertTrue(os.path.exists(os.path.join(self.root, GENERATED_SHIM_SUBDIR, "numpy.pc")))
        self.assertEqual(module.config.paths["XCPPPATH"], [self.numpy_inc])
        self.assertEqual(module.config.libs["main"], ["conv"])
        self.assertEqual(module.config.version, "1.0")
        # The pkg-config executable is logged once, however many packages
        # fall back to pkg-config.
        tree._tryImport("conv")
        self.assertEqual(self.stdout.getvalue().count("Using pkg-config at"), 1)

    def test_fallback_without_runner(self):
        os.environ.pop("CONDA_PREFIX")
        tree = self._make_tree()
        self.assertIsNone(tree._tryImport("conv"))
        self.assertIsNone(tree._tryImport("conv"))
        # The reason is logged once, and construction is not retried.
        self.assertEqual(self.stdout.getvalue().count("Not looking for pkg-config modules"), 1)
        self.assertIn("CONDA_PREFIX is not set", self.stdout.getvalue())

    def test_fallback_shim_write_failure_fails(self):
        with (
            mock.patch.object(dependencies, "_writeShims", side_effect=OSError("disk full")),
            self.assertRaises(SystemExit),
        ):
            self._make_tree()._tryImport("conv")
        self.assertIn("disk full", self.stderr.getvalue())

    def test_fallback_broken_module_fails(self):
        write_pc(
            self.pcdir,
            "lsst_broken",
            "Name: lsst_broken\nDescription: x\nVersion: 1.0\nRequires: lsst_gone\nCflags:\nLibs:\n",
        )
        with self.assertRaises(SystemExit):
            self._make_tree()._tryImport("broken")
        self.assertIn("lsst_gone", self.stderr.getvalue())

    def test_skipped_shims_are_logged(self):
        def write_shims(directory, skipped):
            skipped.append("Not writing pkg-config shim numpy.pc: no numpy")

        with mock.patch.object(dependencies.pkgconfig, "write_shims", side_effect=write_shims):
            dependencies._writeShims(self.root)
        self.assertIn("Not writing pkg-config shim numpy.pc: no numpy.", self.stdout.getvalue())

    def test_failed_configuration_check_fails(self):
        tree = self._make_tree()
        tree.primary = None
        tree.packages["bad"] = types.SimpleNamespace(
            config=types.SimpleNamespace(configure=lambda conf, packages, build: False)
        )
        env = mock.Mock(libs={})
        with self.assertRaises(SystemExit):
            tree.configure(env)
        self.assertIn("bad was found but did not pass configuration checks", self.stderr.getvalue())

    def test_closure_of_fallback_is_listed(self):
        tree = self._make_tree()
        tree.primary = types.SimpleNamespace(config=types.SimpleNamespace(name="prim"))
        # An optional package not found on its own, but in the closure.
        tree.packages["numpy"] = None
        self.assertTrue(tree._recurse("conv"))
        self.assertIn("numpy", tree)
        self.assertEqual(tree["numpy"].config.version, "1.99")
        self.assertEqual(tree.versions, {"numpy": "1.99", "conv": "1.0"})
        # numpy is configured as part of conv, not on its own.
        self.assertEqual(list(tree.packages), ["numpy", "conv"])
        self.assertIsNone(tree.packages["numpy"])

    def test_absent_optional_package_writes_no_shims(self):
        self.assertIsNone(self._make_tree()._tryImport("absent"))
        self.assertFalse(os.path.exists(os.path.join(self.root, GENERATED_SHIM_SUBDIR)))

    def test_clean_and_help_do_not_resolve(self):
        # A present but broken module would fail to resolve.
        write_pc(
            self.pcdir,
            "lsst_broken",
            "Name: lsst_broken\nDescription: x\nVersion: 1.0\nRequires: lsst_gone\nCflags:\nLibs:\n",
        )
        for option in ("clean", "help"):
            with (
                self.subTest(option=option),
                mock.patch.object(state.env, "GetOption", lambda name, option=option: name == option),
            ):
                tree = self._make_tree()
                module = tree._tryImport("broken")
                self.assertEqual(module.config.name, "broken")
                self.assertEqual(module.dependencies, {})
                tree.packages["broken"] = module
                self.assertEqual(tree.versions, {"broken": "unknown"})
                self.assertFalse(os.path.exists(os.path.join(self.root, GENERATED_SHIM_SUBDIR)))
                self.assertIsNone(tree._tryImport("absent"))

    def test_fallback_not_used_for_primary(self):
        write_pc(self.pcdir, "lsst_prim", "Name: lsst_prim\nDescription: x\nVersion: 1.0\nCflags:\nLibs:\n")
        with self.assertRaises(SystemExit):
            dependencies.PackageTree("prim")
        self.assertIn("Failed to load primary package configuration for prim", self.stderr.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.root, GENERATED_SHIM_SUBDIR)))
        # As a dependency, the same module is used.
        self.assertIsNotNone(self._make_tree()._tryImport("prim"))


class ConfigurePkgConfigTestCase(unittest.TestCase):
    """Tests for `lsst.sconsUtils.dependencies._configurePkgConfig`."""

    def test_resolution_failure_fails(self):
        with tempfile.TemporaryDirectory() as root:
            with open(template_path(root, "absent"), "w") as f:
                f.write("Name: lsst_absent\nDescription: x\nVersion: @VERSION@\nRequires: lsst_gone\n")
            env = mock.MagicMock(GetOption=lambda name: None)
            env.__getitem__.side_effect = {"version": "1.0"}.__getitem__
            with (
                mock.patch.dict(os.environ, {"CONDA_PREFIX": root}),
                mock.patch.object(state, "env", env),
                mock.patch.object(state.log, "traceback", False),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit),
            ):
                dependencies._configurePkgConfig(root, "absent")
            self.assertTrue(os.path.exists(output_path(root, "absent")))
        # lsst_absent itself is written, but its requirement is missing.
        self.assertIn("lsst_absent", stderr.getvalue())


class VersionModuleTestCase(unittest.TestCase):
    """Tests for the ``__dependency_versions__`` written by
    `~lsst.sconsUtils.builders.VersionModule`."""

    def test_dependency_versions(self):
        for versions, expected in (
            ({"base": "1.0", "gone": None}, "{\n    'base': '1.0',\n    'gone': None,\n}\n"),
            # A pkg-config Version field is free text.
            ({"odd": 'a"b\\c'}, "{\n    'odd': 'a\"b\\\\c',\n}\n"),
            ({}, "{}\n"),
        ):
            with self.subTest(versions=versions), tempfile.TemporaryDirectory() as d:
                env = SCons.Environment.Environment(tools=[])
                env.dependencies = types.SimpleNamespace(versions=versions)
                output = os.path.join(d, "version.py")
                node = env.VersionModule(output, versionString="git")[0]
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    node.get_builder().action.execfunction(target=[node], source=[], env=env)
                with open(output) as f:
                    contents = f.read()
                self.assertIn("__dependency_versions__: dict[str, str | None] = " + expected, contents)
                namespace = {}
                exec(contents, namespace)
                self.assertEqual(namespace["__dependency_versions__"], versions)


class RemovesGeneratedPcTestCase(unittest.TestCase):
    """Tests for when ``scons --clean`` removes the generated ``.pc``."""

    @staticmethod
    def _env(**options):
        return types.SimpleNamespace(GetOption=lambda name: options.get(name))

    def test_conditions(self):
        removes = dependencies._removesGeneratedPc
        self.assertTrue(removes(self._env(clean=True), []))
        self.assertFalse(removes(self._env(clean=True), ["install"]))
        self.assertFalse(removes(self._env(clean=True, no_exec=True), []))
        self.assertFalse(removes(self._env(help=True), []))
        self.assertFalse(removes(self._env(), []))


class RemoveGeneratedPcTestCase(unittest.TestCase):
    """Tests for `remove_generated_pc`."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = self._tmpdir.name
        self.output = output_path(self.root, "afw")
        self.pcdir = os.path.dirname(self.output)

    def test_removes_file_and_empty_directory(self):
        os.makedirs(self.pcdir)
        with open(self.output, "w") as f:
            f.write("x")
        self.assertTrue(remove_generated_pc(self.root, "afw"))
        self.assertFalse(os.path.exists(self.output))
        self.assertFalse(os.path.exists(self.pcdir))
        # lib/ itself is left alone.
        self.assertTrue(os.path.isdir(os.path.join(self.root, "lib")))

    def test_keeps_non_empty_directory(self):
        os.makedirs(self.pcdir)
        with open(self.output, "w") as f:
            f.write("x")
        other = os.path.join(self.pcdir, "other.pc")
        with open(other, "w") as f:
            f.write("y")
        self.assertTrue(remove_generated_pc(self.root, "afw"))
        self.assertFalse(os.path.exists(self.output))
        self.assertTrue(os.path.exists(other))

    def test_missing_file(self):
        self.assertFalse(remove_generated_pc(self.root, "afw"))
        os.makedirs(self.pcdir)
        self.assertFalse(remove_generated_pc(self.root, "afw"))
        # An empty directory not holding our file is left alone.
        self.assertTrue(os.path.isdir(self.pcdir))


if __name__ == "__main__":
    unittest.main()
