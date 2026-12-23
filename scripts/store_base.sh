#!/usr/bin/env bash
# Compile v2's base for game build BUILD and ABI: the APK's own Cargo build, as Starling's android-sdk workflow makes
# it (tools/android_native_sdk.py `prepare`, then build_apk.py with -C prefer-dynamic), so a mod's library builds
# beside it in a minute (android_native_sdk.py `mods`) against the very libraries the APK ships. Only trusted code
# runs here, and only store-base.yml writes this cache. Its folders are the cache's, so they never change:
# ~/store (the checkout with its target, and Cargo's home), ~/android, ~/.rustup.
#
# Given APK (a Nightly's APK on GitHub), each of the game's libraries built here is checked against the APK's: a mod
# built beside libraries that differ from the phone's would not load there.
#
# With CHECK=1 (corpus.yml), a base for `cargo check` instead: the same checkout, staging and preparation, then
# build_apk.py --check, which checks the game's crates with the APK's flags and fetches what the sandbox's checks
# need; no library, no patch tool (no mixin mod is checked), nothing compared with an APK. Its cache is never written.
set -euo pipefail
[[ "${BUILD:-}" =~ ^[0-9a-f]{40}$ ]] || { echo "Not a build: ${BUILD:-}"; exit 1; }
CHECK=${CHECK:-}
# COMPAT=1 applies this build's compatibility patches (scripts/compat/<build>/*.patch) after staging, so mods
# written for an older API compile beside the base. PROTOTYPE=1 keeps the result out of the store's builds.json
# (compat-prototype.yml); its cache is the compat one, never store2's.
COMPAT=${COMPAT:-}
PROTOTYPE=${PROTOTYPE:-}
# The checkout this script runs from, which holds the compat patches; the base is built in ~/store.
repo=$(pwd -P)
# The profile players' Nightlies are built with (android.yml: `fast`, as releases), or `quick` for tests.
[[ "${PROFILE:-}" =~ ^(fast|quick)$ ]] || { echo "Not a profile: ${PROFILE:-}"; exit 1; }
# Dynamic Rust libraries are how arm64 packages the game (official APK:
# separate dylibs). Other ABIs ship one statically linked library, so
# they build without prefer-dynamic (build_apk.py rust_dylib_build()).
if [ "$ABI" = "arm64-v8a" ]; then LINK_FLAGS="-C prefer-dynamic"; else LINK_FLAGS=""; fi
triple=$(python3 -I -c 'import os, sys; sys.path.insert(0, "scripts"); import store; print(store.TARGETS[os.environ["ABI"]])')
# The cache this base belongs in (store-base.yml, mod.yml, compat-prototype.yml name the same): a compat base's
# source is patched, so it must never be written under the production store2 key.
if [ -n "$COMPAT" ]; then cache_key="store3-${BUILD}-${ABI}-compat1"; else cache_key="store2-${BUILD}-${ABI}-${PROFILE}"; fi
echo "The base cache key: $cache_key"
if [ -n "${GITHUB_ENV:-}" ]; then echo "BASE_CACHE_KEY=$cache_key" >> "$GITHUB_ENV"; fi
if [ -n "$PROTOTYPE" ]; then
  echo "PROTOTYPE=1: the base is not registered in the store's builds.json."
fi
root=$HOME/store
NDK=28.2.13676358

rm -rf "$root"
git init -q "$root/source"
git -C "$root/source" fetch -q --depth 1 https://github.com/starling-client/starling "$BUILD"
git -C "$root/source" checkout -q --detach FETCH_HEAD

# The NDK, the build tools and the platform build_apk.py pins, where the sandbox finds them. store-base.yml installs
# them before `room.sh clean` deletes the runner's SDK, sdkmanager with it.
if [ ! -d "$HOME/android/ndk/$NDK" ]; then
  (yes || true) | "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$HOME/android" \
    --install "ndk;$NDK" "build-tools;35.0.0" "platforms;android-36" | tail -3
fi
export ANDROID_HOME=$HOME/android ANDROID_NDK_HOME=$HOME/android/ndk/$NDK

cd "$root/source"
# The Rust the game pins (tools/ci/rust-version), with the std's source build_apk.py builds the std from.
rm -rf "$HOME/.rustup" "$HOME/.cargo"
curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path --profile minimal --default-toolchain none
# shellcheck disable=SC1091
. "$HOME/.cargo/env"
GITHUB_ENV='' bash tools/ci/rustup_install.sh --profile minimal --component rust-src --target "$triple"
cargo install cargo-ndk --version 3.5.4 --locked
# A game that stages (tools/prebuilt_game.py `stage`): the APK's arm64 game is built from its staged copy, a slot in
# each function (android.yml), so the base is too. The commit's unstaged source stays beside it (.unstaged), which
# a mixin mod's patch crate copies its functions out of, and sunrise-android-patch is built with the horizon-mixins
# tool fetched (.android-patch-home): the sandbox has no network (android_native_sdk.py `mods`, mod_lib.py).
if python3 tools/prebuilt_game.py --help 2>/dev/null | grep -q "stage"; then
  started=$(date +%s)
  # --widen where the game has it: its crates public before the stage pass, as android.yml builds the APK.
  widen=$(python3 tools/prebuilt_game.py stage --help 2>/dev/null | grep -q -- --widen && echo --widen || true)
  staged=$(python3 tools/prebuilt_game.py stage "$root/staging" $widen | tail -1)
  rsync -a --delete --exclude .git --exclude target "$staged/" ./
  # The game's crates public, as android.yml builds the APK (Horizon mods name items Sunrise's split made private).
  [ -f tools/android_widen.py ] && python3 tools/android_widen.py .
  mv "$root/staging/stage-in" .unstaged
  rm -rf "$root/staging"
  # The compat patches, on the staged source every mod build reads (and prepare indexes below): a patch that
  # does not apply stops the base, rather than building one that is silently not the compat one.
  if [ -n "$COMPAT" ]; then
    patches=$repo/scripts/compat/$BUILD
    ls "$patches"/*.patch > /dev/null 2>&1 || { echo "No compat patches in $patches"; exit 1; }
    for patch in "$patches"/*.patch; do
      echo "Compat patch: ${patch##*/}"
      if ! git apply "$patch"; then
        # The staged file where the patch expected it, so a failing context is readable in the log.
        file=$(sed -n 's|^+++ b/||p' "$patch" | head -1)
        line=$(sed -n 's|^@@ -\([0-9]*\).*|\1|p' "$patch" | head -1)
        echo "::error::${patch##*/} does not apply; $file around line $line:"
        sed -n "$(( line > 25 ? line - 25 : 1 )),$(( line + 25 ))p" "$file" || true
        exit 1
      fi
    done
  fi
  if [ -z "$CHECK" ]; then
    CARGO_TARGET_DIR=target/host-tools cargo build -q --release -p sunrise-native-build --bin sunrise-android-patch
    SUNRISE_ANDROID_PATCH_HOME=$PWD/.android-patch-home target/host-tools/release/sunrise-android-patch --tool
  fi
  echo "The staged game and the patch tool: $(( $(date +%s) - started )) s"
fi
python3 tools/android_native_sdk.py prepare
# The game's build identity as each mod's build gives it (mod_lib.py): horizon-mod-host's build script reads it
# (rerun-if-env-changed), so a base built without it had Cargo build the whole game again for every mod, some 15
# minutes, though `git rev-parse HEAD` named the same commit (2026-11-20).
# Either naming: a game built on Sunrise reads SUNRISE_GAME_BUILD_ID.
export HORIZON_GAME_BUILD_ID=$BUILD SUNRISE_GAME_BUILD_ID=$BUILD
started=$(date +%s)
# In the environment each mod's build has (sandbox.sh's `env -i`), not the runner's own: the build scripts of
# android-activity and the like read the environment (cc's rerun-if-env-changed), so with a base built in the runner's,
# every build a phone asked for compiled android-activity, cpal, horizon-android and horizon-client again, ten minutes
# where the mod alone takes one (2026-11-22).
env -i HOME="$HOME" PATH="$HOME/.cargo/bin:/usr/bin:/bin" LANG=C.UTF-8   ANDROID_HOME="$ANDROID_HOME" ANDROID_NDK_HOME="$ANDROID_NDK_HOME" HORIZON_GAME_BUILD_ID="$BUILD" SUNRISE_GAME_BUILD_ID="$BUILD"   RUSTFLAGS="$LINK_FLAGS"   python3 packaging/android/build_apk.py --abi "$ABI" --profile "$PROFILE" --library-only ${CHECK:+--check}
echo "The game's build: $(( $(date +%s) - started )) s"
if [ -n "$CHECK" ]; then
  mv "$HOME/.cargo" "$root/cargo"
  du -sh "$root/source/target" "$root/cargo"
  exit 0
fi

# The game's libraries as the APK ships them (build_apk.py's entry library and `rust_dylibs`, stripped, with the
# emulated TLS runtime libemutls.so every one of them and every mod needs), by the names build_apk.py gives them:
# which ones they are is the game's to say.
shipped=$root/shipped
mkdir -p "$shipped"
RUSTFLAGS="$LINK_FLAGS" python3 - "$triple" "$PROFILE" "$shipped" <<'EOF'
import os, pathlib, shutil, sys
sys.path.insert(0, "packaging/android")
import build_apk
triple, profile, out = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
built = pathlib.Path("target") / triple / ("debug" if profile == "dev" else profile) / f"lib{build_apk.LIBRARY}.so"
shutil.copyfile(pathlib.Path("target/android") / f"lib{build_apk.LIBRARY}.so", out / f"lib{build_apk.LIBRARY}.so")
build_apk.rust_dylibs(pathlib.Path(os.environ["ANDROID_NDK_HOME"]), built.resolve(), out)
EOF
(cd "$shipped" && sha256sum ./*.so)

if [ -n "${APK:-}" ]; then
  [[ "$APK" =~ ^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/download/ ]] \
    || { echo "An APK is a GitHub release's download, not $APK"; exit 1; }
  curl -fsSL --retry 5 -o "$RUNNER_TEMP/nightly.apk" "$APK"
  mkdir -p "$RUNNER_TEMP/apk"
  unzip -q -o "$RUNNER_TEMP/nightly.apk" "lib/$ABI/*.so" -d "$RUNNER_TEMP/apk"
  # The NDK's own LLVM tools (the runner installs that NDK), else the system's.
  llvm_bin=$(echo "$ANDROID_NDK_HOME"/toolchains/llvm/prebuilt/*/bin)
  if [ -x "$llvm_bin/llvm-readelf" ] && [ -x "$llvm_bin/llvm-nm" ]; then
    READELF=$llvm_bin/llvm-readelf
    NM=$llvm_bin/llvm-nm
  else
    READELF=readelf
    NM=nm
  fi
  soname() { "$READELF" -d "$1" 2>/dev/null | sed -n 's/.*SONAME.*\[\(.*\)\].*/\1/p'; }
  needed() { "$READELF" -d "$1" 2>/dev/null | sed -n 's/.*NEEDED.*\[\(.*\)\].*/\1/p' | sort -u; }
  exports() {
    "$NM" -D --defined-only "$1" 2>/dev/null \
      | awk '$2 ~ /^[TWDBR]$/ { print $3 }' | sed 's/@.*//' | sort -u
  }
  differ=0
  summary="| library | built | APK | result |\n|---|---|---|---|\n"
  for library in "$shipped"/*.so; do
    name=$(basename "$library")
    theirs=$RUNNER_TEMP/apk/lib/$ABI/$name
    if [ ! -f "$theirs" ]; then
      echo "::error::$name is not in the APK"; differ=1
      summary+="| $name | - | - | MISSING |\n"
      continue
    fi
    ours_size=$(stat -c %s "$library"); theirs_size=$(stat -c %s "$theirs")
    failed=""
    [ "$(soname "$library")" = "$(soname "$theirs")" ] || failed+=" soname"
    diff -q <(needed "$library") <(needed "$theirs") >/dev/null || failed+=" needed"
    diff -q <(exports "$library") <(exports "$theirs") >/dev/null || failed+=" symbols"
    if [ -n "$failed" ]; then
      differ=1
      echo "::error::$name is not ABI-compatible (${failed# }):"
      [[ "$failed" == *soname* ]] && echo "  ours: $(soname "$library")  apk: $(soname "$theirs")"
      if [[ "$failed" == *needed* ]]; then
        echo "  NEEDED diff (- ours, + apk):"
        diff <(needed "$library") <(needed "$theirs") | sed -n 's/^</  -/p; s/^>/  +/p' | head -20
      fi
      if [[ "$failed" == *symbols* ]]; then
        echo "  symbol diff (- ours, + apk), first 20:"
        diff <(exports "$library") <(exports "$theirs") | sed -n 's/^</  -/p; s/^>/  +/p' | head -20
      fi
      summary+="| $name | $ours_size | $theirs_size | FAIL:${failed} |\n"
    else
      echo "$name: ABI-compatible (built $ours_size B, APK $theirs_size B)"
      summary+="| $name | $ours_size | $theirs_size | PASS |\n"
    fi
  done
  { echo "### Base library ABI check"; echo -e "$summary"; } >> "$GITHUB_STEP_SUMMARY"
  [ "$differ" = 0 ] || exit 1
  echo "Every library of the game is ABI-compatible with the APK's."
fi

# Cargo's home goes with the base: the sandbox has no network to fetch crates.
mv "$HOME/.cargo" "$root/cargo"
du -sh "$root/source/target" "$root/cargo" "$HOME/android" "$HOME/.rustup"

# Every Compile restores this cache before anything else, its longest wait (some 40 s for 2.6 GB): what a
# mod's build never reads leaves it. A mod builds with the NDK alone (cargo-ndk), for this ABI only, and
# runs the patch tool's program (mod_lib.py SUNRISE_ANDROID_PATCH), not its build. Cargo's crate archives
# (registry/cache) stay: without them the offline sandbox tries to download every crate again.
ndk=$HOME/android/ndk/$NDK
llvm=$ndk/toolchains/llvm/prebuilt/linux-x86_64
case "$triple" in
  armv7-*) sysroot_arch=arm-linux-androideabi; rt_arch=arm ;;
  *) sysroot_arch=$triple; rt_arch=${triple%%-*} ;;
esac
rm -rf "$HOME/android/build-tools" "$HOME/android/platforms" \
  "$ndk/simpleperf" "$ndk/shader-tools" "$ndk/prebuilt" "$ndk/python-packages"
for lib in "$llvm"/sysroot/usr/lib/*-linux-android*; do
  [ "$(basename "$lib")" = "$sysroot_arch" ] || rm -rf "$lib"
done
# The other ABIs' compiler runtimes (libclang_rt.*-<arch>-android.*); the folders stay, small.
for runtime in "$llvm"/lib/clang/*/lib/linux/*; do
  [ -f "$runtime" ] || continue
  case "$(basename "$runtime")" in
    *"-$rt_arch-android"*) ;;
    *-android*) rm -f "$runtime" ;;
  esac
done
tool=$root/source/target/host-tools/release/sunrise-android-patch
if [ -x "$tool" ]; then
  mv "$tool" "$root/patch-tool"
  rm -rf "$root/source/target/host-tools"
  mkdir -p "$(dirname "$tool")"
  mv "$root/patch-tool" "$tool"
fi
echo "Pruned for the cache:"
du -sh "$root/source/target" "$root/cargo" "$HOME/android" "$HOME/.rustup"
