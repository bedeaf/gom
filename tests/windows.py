"""Exercise discovery and inspect the actual bwrap argv without running a game."""
import os
import shlex
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

GOM = Path(__file__).resolve().parents[1] / "bin/gom"


def pe(path, machine=0x14c, flags=0x102):
    header = bytearray(256)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 60, 128)
    struct.pack_into("<4sH", header, 128, b"PE\0\0", machine)
    struct.pack_into("<H", header, 150, flags)
    path.write_bytes(header)
    return path


class Windows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.game = self.home / "Games/Night Run"
        self.game.mkdir(parents=True)
        self.exe = pe(self.game / "NightRun.EXE")
        self.common = self.home / ".local/share/Steam/steamapps/common"
        self.runtime = self.common / "Proton 11.0/files"
        self.env = dict(os.environ, HOME=tmp.name, XDG_RUNTIME_DIR=tmp.name,
                        XDG_DATA_HOME=str(self.home / "data"), DISPLAY="", GOM_WINE="proton")

    def gom(self, *args, code=0):
        p = subprocess.run([GOM, *args], capture_output=True, text=True, env=self.env, timeout=15, check=False)
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        if code == 0:
            self.assertEqual(p.stderr, "")
        return p.stdout.splitlines()

    def install_runtime(self, root=None):
        root = root or self.runtime
        for folder in ("bin", "lib/wine", "share/wine"):
            (root / folder).mkdir(parents=True)
        for name in ("wine", "wineserver"):
            path = root / "bin" / name
            path.write_text("#!/bin/sh\ntouch \"$HOME/host-wine\"\n")
            path.chmod(0o755)

    def dry(self, *args):
        lines = self.gom("--dry-run", "-m", *args)
        return [shlex.split(line) for line in lines if line]

    def test_directory_prefers_game_over_tools(self):
        pe(self.game / "setup.exe")
        pe(self.game / "unins000.exe")
        pe(self.game / "UnityCrashHandler64.exe")
        self.assertEqual(self.gom("--launchers", self.game), ["NightRun.EXE", "setup.exe"])

    def test_native_launcher_still_wins(self):
        (self.game / "start.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.gom("--launchers", self.game), ["start.sh"])
        _, game = self.dry(self.game)
        self.assertNotIn("WINEPREFIX", game)
        self.assertIn("/game/start.sh", game)

    def test_ambiguous_games_require_a_choice(self):
        self.exe.rename(self.game / "Single.exe")
        pe(self.game / "Multi.exe", machine=0x8664)
        self.assertCountEqual(self.gom("--launchers", self.game, code=3), ["Single.exe", "Multi.exe"])

    def test_reject_non_programs(self):
        self.exe.write_bytes(b"MZjunk")
        self.exe.chmod(0o755)
        pe(self.game / "Library.exe", flags=0x2102)
        (self.game / "Other.exe").symlink_to(pe(self.home / "outside.exe"))
        self.assertEqual(self.gom("--launchers", self.game, code=4), [])
        self.install_runtime()
        self.gom("--dry-run", "-m", self.exe, code=1)

    def test_exe_link_cannot_switch_game_directory(self):
        self.install_runtime()
        elsewhere = self.home / "other"
        elsewhere.mkdir()
        link = self.game / "alias.exe"
        link.symlink_to(pe(elsewhere / "game.exe"))
        self.gom("--dry-run", "-m", link, code=1)

    def test_wine_in_game_cage_only(self):
        self.install_runtime()
        self.exe.chmod(0o755)
        display, game = self.dry("-e", "WINEPREFIX=/tmp/shared", self.game, "--", "one two", "$(id)")
        self.assertFalse((self.home / "host-wine").exists())
        self.assertNotIn(str(self.runtime), display)
        self.assertIn("--unshare-all", game)
        self.assertIn("--disable-userns", game)
        self.assertNotIn("--share-net", game)
        self.assertIn("--overlay", game)
        self.assertNotIn("/tmp/.X11-unix/X0", game)
        self.assertIn(str(self.home / "data/gom/Night_Run/home"), game)
        mounts = [(game[i+1], game[i+2]) for i, opt in enumerate(game) if opt == "--ro-bind"]
        self.assertEqual([(src, dst) for src, dst in mounts if "/Steam/" in src],
                         [(str(self.runtime), "/opt/gom/wine")])
        env = {game[i+1]: game[i+2] for i, opt in enumerate(game) if opt == "--setenv"}
        self.assertEqual(env["WINEPREFIX"], "/home/player/.wine")
        self.assertEqual(env.get("WINEARCH"), "wow64")
        self.assertIn("/opt/gom/wine", game[game.index("/opt/gom/lock"):])
        self.assertEqual(game[-4:], ["/opt/gom/wine/bin/wine", "/game/NightRun.EXE", "one two", "$(id)"])

    def test_explicit_exe_and_private_profile(self):
        self.install_runtime()
        installed = self.home / "data/gom/myprofile/home/.wine/drive_c/Game"
        installed.mkdir(parents=True)
        _, game = self.dry(pe(installed / "Some Game.exe"))
        self.assertNotIn("--overlay", game)
        self.assertIn(str(self.home / "data/gom/myprofile/home"), game)
        self.assertEqual(game[-1], "/home/player/.wine/drive_c/Game/Some Game.exe")

    def test_no_runtime_or_symlink_to_home_fails_closed(self):
        self.gom("--dry-run", "-m", self.exe, code=1)
        self.install_runtime(self.home)
        self.runtime.parent.mkdir(parents=True)
        self.runtime.symlink_to(self.home)
        self.gom("--dry-run", "-m", self.exe, code=1)

    def test_no_host_x_for_windows(self):
        self.install_runtime()
        self.gom("--dry-run", "-m", "--direct-x", self.exe, code=1)

    def prefix_runner(self):
        """Return a function that runs the game cage's shell program with stub Wine tools."""
        self.install_runtime()
        _, game = self.dry(self.exe)
        i = game.index("/opt/gom/wine/bin/wineserver")
        self.assertEqual(game[i - 3:i - 1], ["/bin/sh", "-c"])
        program = game[i - 1]
        bin_dir = self.home / "stub"
        bin_dir.mkdir()
        log = self.home / "calls"
        # The stub wine records each call with its prefix. "wineboot -i" builds a prefix;
        # FAIL_BOOT makes wineboot fail, HANG_BOOT simulates a kill in the middle of setup.
        (bin_dir / "wine").write_text(
            "#!/bin/sh\n"
            'echo "wine $* @${WINEPREFIX##*/}" >> "$LOG"\n'
            'if [ "$1" = wineboot ]; then\n'
            '  [ -n "$FAIL_BOOT" ] && exit 1\n'
            '  mkdir -p "$WINEPREFIX" && echo "$1 $2" >> "$WINEPREFIX/system.reg"\n'
            '  [ -n "$HANG_BOOT" ] && kill -9 $PPID\n'
            "fi\n"
            "exit 0\n")
        (bin_dir / "wineserver").write_text('#!/bin/sh\necho "wineserver $* @${WINEPREFIX##*/}" >> "$LOG"\n')
        for f in bin_dir.iterdir():
            f.chmod(0o755)
        prefix = self.home / "pfx/.wine"
        prefix.parent.mkdir()

        def run(**extra):
            log.unlink(missing_ok=True)
            env = dict(PATH="/usr/bin:/bin", WINEPREFIX=str(prefix), LOG=str(log), **extra)
            subprocess.run(["/bin/sh", "-c", program, bin_dir / "wineserver", bin_dir / "wine", "/game/a.exe"],
                           env=env, timeout=15, check=False)
            return log.read_text().splitlines() if log.exists() else []
        return prefix, run

    def test_new_prefix_is_built_aside_then_moved_in(self):
        prefix, run = self.prefix_runner()
        self.assertEqual(run(), ["wine wineboot -i @.wine.gom-new", "wineserver -w @.wine.gom-new",
                                 "wine /game/a.exe @.wine", "wineserver -w @.wine"])
        self.assertTrue((prefix / ".gom-ready").exists())
        self.assertFalse(prefix.with_name(".wine.gom-new").exists())
        self.assertEqual(run(), ["wine /game/a.exe @.wine", "wineserver -w @.wine"])

    def test_interrupted_setup_is_redone(self):
        prefix, run = self.prefix_runner()
        run(HANG_BOOT="1")
        self.assertFalse(prefix.exists())
        self.assertTrue(prefix.with_name(".wine.gom-new").exists())
        self.assertEqual(run()[0], "wine wineboot -i @.wine.gom-new")
        self.assertEqual((prefix / "system.reg").read_text(), "wineboot -i\n")
        self.assertTrue((prefix / ".gom-ready").exists())

    def test_unconfirmed_prefix_is_updated_once(self):
        prefix, run = self.prefix_runner()
        prefix.mkdir()
        (prefix / "user.reg").write_text("settings\n")
        self.assertEqual(run(), ["wine wineboot -u @.wine", "wineserver -w @.wine",
                                 "wine /game/a.exe @.wine", "wineserver -w @.wine"])
        self.assertEqual((prefix / "user.reg").read_text(), "settings\n")
        self.assertEqual(run(), ["wine /game/a.exe @.wine", "wineserver -w @.wine"])

    def test_failed_setup_still_starts_game_unconfirmed(self):
        prefix, run = self.prefix_runner()
        prefix.mkdir()
        self.assertEqual(run(FAIL_BOOT="1")[-2:], ["wine /game/a.exe @.wine", "wineserver -w @.wine"])
        self.assertFalse((prefix / ".gom-ready").exists())

    @unittest.skipUnless(Path(os.getenv("XDG_RUNTIME_DIR", "/run")).joinpath("pulse/native").is_socket()
                         and not Path("/usr/bin/pulseaudio").exists(), "requires a Pulse socket without a daemon")
    def test_private_audio_helper_stays_in_the_audio_cage(self):
        self.install_runtime()
        helper = self.home / ".local/libexec/gom/pulseaudio"
        helper.parent.mkdir(parents=True)
        helper.touch(mode=0o700)
        (self.home / "pulse").symlink_to(Path(os.environ["XDG_RUNTIME_DIR"]) / "pulse")
        lines = self.gom("--dry-run", self.exe)
        cages = [shlex.split(line) for line in lines if line]
        self.assertEqual(len(cages), 3)
        display, audio, game = cages
        self.assertNotIn(str(helper), display + game)
        self.assertNotIn(str(self.runtime), audio)
        i = audio.index(str(helper))
        self.assertEqual(audio[i-1], "--ro-bind")
        self.assertIn(audio[i+1], audio[audio.index("/opt/gom/lock") + 1:])
        self.assertIn("--disallow-module-loading", audio)
        self.assertNotIn(self.env["XDG_RUNTIME_DIR"] + "/pulse/native", audio + game)
        self.assertIn("PULSE_SERVER", game)


if __name__ == "__main__":
    unittest.main()
