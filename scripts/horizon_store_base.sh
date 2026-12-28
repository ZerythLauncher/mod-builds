#!/usr/bin/env bash
# Horizon compile's base for engine build BUILD and ABI: the horizon-rust/horizon checkout at that commit, patched
# for Android by Zeryth-Launcher's scripts (horizon_android_sdk.py: stage, prepare, build), so a Horizon mod's
# library builds beside it in the sandbox (horizon_mod_lib.py) against the very libraries the APK ships. Only
# trusted code runs here, and only horizon-store-base.yml writes this cache. Its folders are the cache's, so they
# never change: ~/store (the checkout with its target, and Cargo's home), ~/android, ~/.rustup.
#
# Given APK (a Nightly's APK on GitHub), each of the engine's libraries built here is checked against the APK's: a
# mod built beside libraries that differ from the phone's would not load there.
set -euo pipefail
[[ "${BUILD:-}" =~ ^[0-9a-f]{40}$ ]] || { echo "Not a build: ${BUILD:-}"; exit 1; }
ABI=${ABI:-arm64-v8a}
PROFILE=${PROFILE:-fast}
[[ "$PROFILE" = "fast" ]] || { echo "Not a profile: ${PROFILE:-}"; exit 1; }
LAUNCHER=${LAUNCHER:-feat/horizon-engine-spike}
triple=$(python3 -I -c 'import os, sys; sys.path.insert(0, "scripts"); import horizon_store; print(horizon_store.TARGETS[os.environ["ABI"]])')
root=$HOME/store
NDK=28.2.13676358

rm -rf "$root"
git init -q "$root/source"
git -C "$root/source" fetch -q --depth 1 https://github.com/horizon-rust/horizon "$BUILD"
git -C "$root/source" checkout -q --detach FETCH_HEAD

# The NDK, the build tools and the platform the build pins, where the sandbox finds them. horizon-store-base.yml
# installs them before `room.sh clean` deletes the runner's SDK, sdkmanager with it.
if [ ! -d "$HOME/android/ndk/$NDK" ]; then
  (yes || true) | "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$HOME/android" \
    --install "ndk;$NDK" "build-tools;35.0.0" "platforms;android-36" | tail -3
fi
export ANDROID_HOME=$HOME/android ANDROID_NDK_HOME=$HOME/android/ndk/$NDK

cd "$root/source"
# The Rust the engine pins (tools/ci/rust-version), with the std's source and the Android target.
rm -rf "$HOME/.rustup" "$HOME/.cargo"
curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path --profile minimal --default-toolchain none
# shellcheck disable=SC1091
. "$HOME/.cargo/env"
GITHUB_ENV='' bash tools/ci/rustup_install.sh --profile minimal --component rust-src --target "$triple"
cargo install cargo-ndk --version 4.1.2 --locked
cargo ndk --version

# Zeryth-Launcher's Horizon Android scripts: the patcher, and horizon_android_sdk.py into the checkout's tools.
if ! git clone -q --depth 1 --branch "$LAUNCHER" https://github.com/ZerythLauncher/Zeryth-Launcher "$root/zl"; then
  rm -rf "$root/zl"
  git init -q "$root/zl"
  git -C "$root/zl" fetch -q --depth 1 https://github.com/ZerythLauncher/Zeryth-Launcher "$LAUNCHER"
  git -C "$root/zl" checkout -q --detach FETCH_HEAD
fi
cp "$root/zl/.github/scripts/horizon_android_sdk.py" "$root/source/tools/horizon_android_sdk.py"
python3 "$root/zl/.github/scripts/patch_horizon_android.py" "$root/source"

# Stage and prepare the game, as the launcher's own build does.
python3 tools/horizon_android_sdk.py stage . "$BUILD"
python3 tools/horizon_android_sdk.py prepare .

# Build the engine and collect its libraries in the environment each mod's build has (sandbox.sh's `env -i`), so
# the sandbox's mod builds reuse the base's fingerprints (the build script sets RUSTFLAGS and the rest itself).
shipped=$root/shipped
started=$(date +%s)
env -i HOME="$HOME" PATH="$HOME/.cargo/bin:/usr/bin:/bin" LANG=C.UTF-8 \
  ANDROID_HOME="$ANDROID_HOME" ANDROID_NDK_HOME="$ANDROID_NDK_HOME" HORIZON_GAME_BUILD_ID="$BUILD" \
  python3 tools/horizon_android_sdk.py build . "$shipped" --profile "$PROFILE" --abi "$ABI"
echo "The engine's build: $(( $(date +%s) - started )) s"
[ -f "$shipped/libhorizon.so" ] || { echo "No libhorizon.so in $shipped"; exit 1; }
[ -f "$shipped/libraries.txt" ] || { echo "No libraries.txt in $shipped"; exit 1; }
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
    # Demangled names: mangled Rust hashes shift when a module gains items,
    # which is not an ABI break. Compare semantics.
    "$NM" -D -C --defined-only "$1" 2>/dev/null \
      | awk '$2 ~ /^[TWDBR]$/ { n=""; for (i=3; i<=NF; i++) n=n $i " "; sub(/@.*/, "", n); print n }' | LC_ALL=C sort -u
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
    # Superset, not equality: every APK export must exist (demangled) in ours.
    missing_symbols=$(LC_ALL=C comm -23 <(exports "$theirs") <(exports "$library"))
    [ -z "$missing_symbols" ] || failed+=" symbols"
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
      added_symbols=$(LC_ALL=C comm -13 <(exports "$theirs") <(exports "$library") | wc -l)
      [ "$added_symbols" = 0 ] || echo "  $name: +$added_symbols added symbols"
      echo "$name: ABI-compatible (built $ours_size B, APK $theirs_size B)"
      summary+="| $name | $ours_size | $theirs_size | PASS |\n"
    fi
  done
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    { echo "### Base library ABI check"; echo -e "$summary"; } >> "$GITHUB_STEP_SUMMARY"
  fi
  [ "$differ" = 0 ] || exit 1
  echo "Every library of the engine is ABI-compatible with the APK's."
fi

# Cargo's home goes with the base: the sandbox has no network to fetch crates.
mv "$HOME/.cargo" "$root/cargo"
du -sh "$root/source/target" "$root/cargo" "$HOME/android" "$HOME/.rustup"

# Every Horizon mod build restores this cache before anything else: what a mod's build never reads leaves it. A mod
# builds with the NDK alone (cargo-ndk), for this ABI only. Cargo's crate archives (registry/cache) stay: without
# them the offline sandbox tries to download every crate again.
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
echo "Pruned for the cache:"
du -sh "$root/source/target" "$root/cargo" "$HOME/android" "$HOME/.rustup"
