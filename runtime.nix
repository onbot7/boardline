with import <nixpkgs> {};
buildEnv {
  name = "scrcpy-chess-runtime";
  paths = [
    stockfish stdenv.cc.cc.lib zlib python313Packages.pyqt6 python313Packages.pyqt6-sip
    (runCommand "boardline-scrcpy-server" {
      server = fetchurl {
        url = "https://github.com/Genymobile/scrcpy/releases/download/v5.1/scrcpy-server-v5.1";
        sha256 = "7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739";
      };
    } "mkdir -p $out/share/scrcpy; ln -s $server $out/share/scrcpy/scrcpy-server")
  ];
  pathsToLink = [ "/lib" "/bin" "/share/scrcpy" ];
}
