{
  description = "Stacked GitHub pull requests for Jujutsu";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs =
    {
      self,
      nixpkgs,
    }:
    let
      inherit (nixpkgs) lib;

      inherit (lib) fromTOML;
      inherit (lib.attrsets) genAttrs;
      inherit (lib.lists) findFirst;
      inherit (lib.meta) getExe;
      inherit (lib.sources) cleanSource;
      inherit (lib.strings) makeBinPath;
      inherit (lib.trivial) readFile;

      forAllSystems = genAttrs [
        "aarch64-darwin"
        "aarch64-linux"
        "x86_64-linux"
      ];

      pyproject = fromTOML (readFile ./pyproject.toml);

      uvLock = fromTOML (readFile ./uv.lock);

      # The project's own `uv.lock` entry lists its resolved runtime dependencies, so reading
      # the names there keeps the dependency set and the pinned versions on one snapshot.
      # Marker-carrying entries would be read as unconditional.
      uvLockedProject = findFirst (
        p: p.name == pyproject.project.name
      ) (throw "uv.lock has no ${pyproject.project.name} entry") uvLock.package;

      dependencyNames = map (dependency: dependency.name) uvLockedProject.dependencies;

      mainProgram = "jj-stack";
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          python3Packages = pkgs.python314Packages;

          # The runtime dependency set follows the names in `uv.lock`; versions come from nixpkgs.
          # A name with no nixpkgs attribute fails evaluation instead of going missing from the
          # build.
          jj-stack = python3Packages.buildPythonApplication {
            pname = pyproject.project.name;
            inherit (pyproject.project) version;
            pyproject = true;
            src = cleanSource ./.;

            build-system = [ python3Packages.hatchling ];

            dependencies = map (name: python3Packages.${name}) dependencyNames;

            # jj-stack shells out to jj, git (backing git repos), and gh (token lookup).
            #
            # *Append* the required tools here, so a tool on the user's PATH wins.
            makeWrapperArgs = [
              "--suffix"
              "PATH"
              ":"
              (makeBinPath [
                pkgs.gitMinimal
                pkgs.gh
                pkgs.jujutsu
              ])
            ];

            # The bundled agent skill ships in the same output. The `installAgentSkills` hook
            # installs every `**/SKILL.md` under the unpacked source to
            # `$out/share/skills/$pname/<skill directory>` from its pre-install hook.
            nativeBuildInputs = [ pkgs.installAgentSkills ];

            # The hook installs whatever its `**/SKILL.md` glob finds, so we can explicitly
            # check and cause the build to fail if the skill can't be found.
            #
            # Can't use `installCheckPhase` because `mk-python-derivation.nix` replaces it
            # with `checkPhase` and derives `doInstallCheck` from `doCheck`, which is disabled
            # below.
            postInstall = ''
              if ! test -f "$out/share/skills/jj-stack/jj-stack/SKILL.md"; then
                echo "SKILL.md is missing from $out; did skills/jj-stack move?" >&2
                exit 1
              fi
            '';

            # CI already runs the test suite on every change (`.github/workflows/ci.yml`).
            doCheck = false;

            pythonImportsCheck = [ "jj_stack" ];

            meta = {
              inherit mainProgram;
              inherit (pyproject.project) description;
              homepage = pyproject.project.urls.Homepage;
              license = lib.licenses.asl20;
              maintainers = [
                {
                  name = "PlumJam";
                  email = "git@plumj.am";
                  github = "plumj-am";
                  githubId = 154843404;
                }
              ];
            };
          };
        in
        {
          inherit jj-stack;
          default = jj-stack;
        }
      );

      apps = forAllSystems (system: {
        default = {
          type = "app";
          program = getExe self.packages.${system}.jj-stack;
          meta = {
            inherit mainProgram;
            inherit (pyproject.project) description;
          };
        };
      });

      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = [
              pkgs.git
              pkgs.gh
              pkgs.jujutsu
              pkgs.just
              pkgs.python314
              pkgs.python314Packages.uv
            ];
          };
        }
      );

      checks = forAllSystems (system: {
        inherit (self.packages.${system}) jj-stack;
      });
    };
}
