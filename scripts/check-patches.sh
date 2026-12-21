#!/bin/bash
#
# Verifies that the patches in the BR2_GLOBAL_PATCH_DIR directories of a
# product (buildroot-external/patches and board/<board>/patches) apply to the
# package versions the product is configured for.
#
# For every enabled package that has patches in one of these directories the
# Buildroot "<pkg>-patch" target is run, which downloads, extracts and
# patches the package sources exactly like a real build does, but without
# compiling anything.
#
# In addition, it reports packages whose patches are kept in version
# subdirectories only (e.g. patches/uboot/2026.04/), but for which no
# subdirectory matches the configured package version, because Buildroot
# silently applies no patches from such a directory.
#
# Usage: check-patches.sh <build-dir>
#
set -e
set -o pipefail

BUILD_DIR=${1:?usage: $0 <build-dir>}

if [[ ! -f "${BUILD_DIR}/.config" ]]; then
  echo "ERROR: ${BUILD_DIR} is not a configured Buildroot build directory" >&2
  exit 1
fi

# prints the value of one Buildroot make variable
printvar() {
  make -C "${BUILD_DIR}" --no-print-directory -s printvars VARS="$1" | sed -n "s/^$1=//p" | tr -d '"'
}

# returns 0 if the directory contains at least one patch file
has_patches() {
  compgen -G "$1/*.patch" >/dev/null
}

# query the variables in standalone assignments, so that a failing make
# aborts the script instead of resulting in an empty list
patch_dirs=$(printvar BR2_GLOBAL_PATCH_DIR)
packages=$(printvar PACKAGES)
if [[ -z "${packages}" ]]; then
  echo "ERROR: unable to query the enabled packages of ${BUILD_DIR}" >&2
  exit 1
fi
read -r -a PATCH_DIRS <<<"${patch_dirs}"
read -r -a PACKAGES <<<"${packages}"

TARGETS=()
WARNINGS=0
for pkg in "${PACKAGES[@]}"; do
  found=0
  version=
  for dir in "${PATCH_DIRS[@]}"; do
    pkgdir="${dir}/${pkg}"
    [[ -d "${pkgdir}" ]] || continue

    # patches directly in the package directory, which Buildroot applies
    # unless a subdirectory for the configured version exists
    direct=0
    if has_patches "${pkgdir}"; then
      direct=1
      found=1
    fi

    # patches kept in version subdirectories
    versions=()
    for subdir in "${pkgdir}"/*/; do
      if has_patches "${subdir%/}"; then
        versions+=("$(basename "${subdir}")")
      fi
    done
    [[ ${#versions[@]} -gt 0 ]] || continue

    if [[ -z "${version}" ]]; then
      pkgvar=${pkg^^}
      version=$(printvar "${pkgvar//-/_}_VERSION")
    fi
    if [[ " ${versions[*]} " == *" ${version} "* ]]; then
      found=1
    elif [[ ${direct} -eq 0 ]]; then
      echo "WARNING: ${pkg} ${version}: no patches applied from ${pkgdir} (only for: ${versions[*]})"
      echo "::warning::${pkg} ${version}: no patches applied from ${pkgdir#"${PWD}/"} (only for: ${versions[*]})"
      WARNINGS=$((WARNINGS + 1))
    fi
  done

  if [[ ${found} -eq 1 ]]; then
    TARGETS+=("${pkg}-patch")
  fi
done

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  echo "no patches to check"
  exit 0
fi

# remove the sources of a previous run first, because Buildroot does not
# patch a package again when one of its patches changed
echo "checking: ${TARGETS[*]}"
make -C "${BUILD_DIR}" "${TARGETS[@]/%-patch/-dirclean}"
make -C "${BUILD_DIR}" "${TARGETS[@]}"
echo "OK: all patches apply (${#TARGETS[@]} packages, ${WARNINGS} warnings)"
