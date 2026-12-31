# Supply a verified native executable and its accompanying MIT notice.
{ lib, stdenvNoCC, binary, licenseFile, version }:
stdenvNoCC.mkDerivation {
  pname = "rexboard";
  inherit version;
  dontUnpack = true;
  installPhase = ''
    install -Dm755 ${binary} "$out/bin/rexboard"
    install -Dm644 ${licenseFile} "$out/share/licenses/rexboard/LICENSE"
  '';
  meta = {
    homepage = "https://github.com/vanducng/rexboard";
    license = lib.licenses.mit;
    mainProgram = "rexboard";
  };
}
