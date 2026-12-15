{
  description = "qdx training dataset builder";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  inputs.qdx = {
    url = "https://github.com/qdx-lang/qdx/archive/refs/heads/main.tar.gz";
    flake = false;
  };

  outputs =
    { self, nixpkgs, qdx }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forEachSystem = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forEachSystem (pkgs:
        let
          qdxRev = qdx.rev or "";
        in
        {
          dataset = pkgs.runCommand "qdx-dataset" {
            nativeBuildInputs = [ pkgs.python3 ];
            passthru.qdxRev = qdxRev;
          } ''
            python3 ${./build_dataset.py} --qdx ${qdx} --qdx-rev "${qdxRev}" --out-dir $out
          '';
        }
      );
    };
}
