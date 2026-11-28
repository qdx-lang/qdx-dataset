{
  description = "qdx training dataset builder";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  inputs.qdx = {
    url = "github:qdx-lang/qdx/main";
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
      packages = forEachSystem (pkgs: {
        dataset = pkgs.runCommand "qdx-dataset" {
          nativeBuildInputs = [ pkgs.python3 ];
          passthru.qdxRev = qdx.rev;
        } ''
          mkdir -p $out
          python3 ${./build_dataset.py} --qdx ${qdx} --out $out/qdx_dataset.jsonl
        '';
      });
    };
}
