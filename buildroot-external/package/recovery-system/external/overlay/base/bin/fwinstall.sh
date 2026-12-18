#!/bin/sh
# shellcheck shell=dash disable=SC2169,SC2337,SC3010,SC3036,SC3014,SC3015 source=/dev/null
# (SC2337: pipefail is only enabled within dedicated subshells, never globally)
#
# General purpose shell script to prepare and install a firmware update
# either archived or unarchived, verifies its validity and installs it
# unattended accordingly.
#
# Copyright (c) 2018-2026 Jens Maus <mail@jens-maus.de>
# Apache 2.0 License applies
#

get_gzip_uncompressed_size()
{
  local filename="$1"
  local size

  if [[ ! -f "${filename}" ]]; then
    return 1
  fi

  size=$(/bin/gzip -dc "${filename}" 2>/dev/null | wc -c 2>/dev/null | tr -d '[:space:]')
  case "${size}" in
    ''|*[!0-9]*)
      return 1
      ;;
    *)
      if [[ "${size}" -gt 0 ]]; then
        echo "${size}"
        return 0
      fi
      ;;
  esac

  return 1
}

# size of the ext2/3/4 filesystem on a device in bytes (block count * block
# size, from the superblock), empty if it cannot be read
get_ext_fs_size()
{
  local dev="$1"
  local info count size v

  # one superblock read for both values: "<block count> <block size>"
  info=$(/sbin/tune2fs -l "${dev}" 2>/dev/null | awk -F: '
    /^Block count:/ { gsub(/[[:space:]]/,"",$2); c=$2 }
    /^Block size:/  { gsub(/[[:space:]]/,"",$2); s=$2 }
    END { print c " " s }')
  count=${info% *}
  size=${info#* }
  for v in "${count}" "${size}"; do
    case "${v}" in
      ''|*[!0-9]*)
        return 1
        ;;
    esac
  done

  echo $((count * size))
  return 0
}

# last lines of a tool's output joined into one line for the install log,
# which the recovery WebUI shows as HTML: at most 10 lines, without the HTML
# special characters (e2fsck prints e.g. "<The journal inode>" and file names)
log_excerpt()
{
  printf '%s\n' "$1" | grep -v '^[[:space:]]*$' | tail -n 10 | tr -d '<>&' | tr '\n' ';'
}

# space in bytes a file actually occupies on disk, which is less than its
# size for a sparse file
get_alloc_size()
{
  local blocks bsize

  blocks=$(stat -c %b "$1" 2>/dev/null) || return 1
  bsize=$(stat -c %B "$1" 2>/dev/null) || return 1
  echo $((blocks * bsize))
}

# true if dd supports conv=sparse (see write_sparse)
dd_supports_sparse()
{
  /bin/dd if=/dev/null of=/dev/null conv=sparse status=none 2>/dev/null
}

# the space required for unarchiving a disk or filesystem image of $2 bytes
# from $1 compressed bytes: the image is written as sparse file and only
# occupies the space of its data, which is about 2.7 times the compressed
# size (unused space of the partitions/filesystems compresses to nearly
# nothing). Three times the compressed size is used as estimate, the full
# size as upper bound. As this is only an estimate, an extraction running
# out of space is retried after expanding the userfs (see
# fw_expand_userfs). Without sparse support the full size is required.
get_sparse_required_size()
{
  local compressed="$1" full="$2"

  if dd_supports_sparse && [[ $((compressed * 3)) -lt ${full} ]]; then
    echo $((compressed * 3))
  else
    echo "${full}"
  fi
}

# write stdin to the file $1 as sparse file: blocks consisting of NULs only
# are skipped instead of written (dd conv=sparse), so that a mostly empty
# disk or filesystem image only occupies the space of its data. Falls back
# to writing all blocks if dd does not support conv=sparse.
write_sparse()
{
  if dd_supports_sparse; then
    /bin/dd of="$1" bs=64k conv=sparse status=none
  else
    /bin/dd of="$1" bs=64k status=none
  fi
}

# expand the userfs to the end of the disk if the free space is not
# sufficient, at most once per update. Returns 0 if the userfs was expanded
# (AVAILSPACE is updated), 1 if this is not possible or already tried, and
# exits on errors.
fw_expand_userfs()
{
  local rc

  [[ -z "${USERFS_EXPANDED}" ]] || return 1
  USERFS_EXPANDED=1

  expand_userfs_to_max
  rc=$?
  if [[ ${rc} -eq 0 ]]; then
    AVAILSPACE=$(/bin/df -B1 "${TMPDIR}" | tail -1 | awk '{ print $4 }')
    echo -ne "${AVAILSPACE} bytes available after userfs resize, "
    return 0
  elif [[ ${rc} -eq 1 ]]; then
    echo -ne "no userfs resize possible, "
    return 1
  fi
  exit 1
}

# "<size> <name>" of the first disk image (*.img) in the zip archive $1,
# empty if none. The name is everything after the date and time columns of
# the listing, so that it may contain spaces.
get_zip_img_entry()
{
  /usr/bin/unzip -l "$1" 2>/dev/null | awk '
    /^ *[0-9]+ +[0-9][0-9-]+ +[0-9][0-9:]+ +/ {
      name = $0
      sub(/^ *[0-9]+ +[0-9][0-9-]+ +[0-9][0-9:]+ +/, "", name)
      if (name ~ /\.img$/) {
        print $1 " " name
        exit
      }
    }'
}

# name of the disk image (*.img) in the zip archive $1, empty if none
get_zip_img_name()
{
  local entry

  entry=$(get_zip_img_entry "$1")
  [[ -n "${entry}" ]] && echo "${entry#* }"
  return 0
}

# the space required for unarchiving the zip archive $1 with unzip_firmware
get_zip_required_size()
{
  local zipfile="$1"
  local entry full img_size zip_size

  # total unarchived size from the last line of the listing
  full=$(/usr/bin/unzip -l "${zipfile}" 2>/dev/null | tail -1 | awk '{ print $1 }')
  case "${full}" in
    ''|*[!0-9]*)
      return 1
      ;;
  esac

  entry=$(get_zip_img_entry "${zipfile}")
  if [[ -z "${entry}" ]]; then
    echo "${full}"
    return 0
  fi

  # the disk image is written as sparse file (see unzip_firmware), its
  # compressed size is at most the size of the zip file
  img_size=${entry%% *}
  zip_size=$(stat -c%s "${zipfile}" 2>/dev/null)
  case "${img_size}${zip_size}" in
    ''|*[!0-9]*)
      echo "${full}"
      return 0
      ;;
  esac
  echo $(($(get_sparse_required_size "${zip_size}" "${img_size}") + full - img_size))
  return 0
}

# extract the zip archive $1 into directory $2. A disk image (*.img) in it
# is written as sparse file (about 1 GiB instead of its full size of
# 2.3 GiB) at its path in the archive, all other files are extracted as
# they are. On a failure an error message is printed and 1 returned, or
# 2 if the disk image could not be written for lack of space.
unzip_firmware()
{
  local zipfile="$1" dir="$2"
  local img pat out err path rest

  img=$(get_zip_img_name "${zipfile}")
  if [[ -z "${img}" ]]; then
    if ! err=$(/usr/bin/unzip -q -o -d "${dir}" "${zipfile}" 2>&1); then
      echo "ERROR: (unzip: $(log_excerpt "${err}"))"
      return 1
    fi
    return 0
  fi

  # unzip matches member names as patterns, so escape the pattern
  # characters of the name for the exclusion and the extraction
  pat=$(printf '%s' "${img}" | sed 's/[][*?\\]/\\&/g')

  # all files except the disk image
  if ! err=$(/usr/bin/unzip -q -o -d "${dir}" "${zipfile}" -x "${pat}" 2>&1); then
    echo "ERROR: (unzip: $(log_excerpt "${err}"))"
    return 1
  fi

  # the disk image as sparse file at its path in the archive, which must
  # not leave the directory (unzip itself refuses such paths as well)
  case "/${img}/" in
    *"/../"*|//*)
      echo "ERROR: (unzip: invalid path of ${img})"
      return 1
      ;;
  esac
  out="${dir}/${img}"

  # neither the image nor a directory of its path may be a symlink, which
  # the archive could have created with the files extracted above, so that
  # the image cannot be written outside the directory through it
  path="${dir}"
  rest="${img}"
  while true; do
    path="${path}/${rest%%/*}"
    if [[ -L "${path}" ]]; then
      echo "ERROR: (unzip: symlink in path of ${img})"
      return 1
    fi
    # (case: BusyBox ash expands the pattern of [[ == ]] as file glob)
    case "${rest}" in
      */*)
        rest="${rest#*/}"
        ;;
      *)
        break
        ;;
    esac
  done

  if ! mkdir -p "$(dirname "${out}")"; then
    echo "ERROR: (mkdir for ${img})"
    return 1
  fi

  # unzip verifies the CRC at the end of the data and fails on a
  # mismatch, which pipefail passes on.
  if ! err=$(set -o pipefail; { /usr/bin/unzip -p "${zipfile}" "${pat}" | write_sparse "${out}"; } 2>&1); then
    rm -f "${out}"
    err="unzip ${img}: $(log_excerpt "${err}") $(/bin/df -B1 "${dir}" | tail -1 | awk '{ print $4 }') bytes free"
    case "${err}" in
      *"No space left"*)
        echo -ne "${err}, "
        return 2
        ;;
    esac
    echo "ERROR: (${err})"
    return 1
  fi
  echo -ne "$(stat -c%s "${out}") bytes image ($(get_alloc_size "${out}") bytes allocated), "
  return 0
}

# unzip_firmware, retried once after expanding the userfs if it ran out
# of space (the required space is only an estimate)
unzip_firmware_retry()
{
  local rc

  unzip_firmware "$1" "$2"
  rc=$?
  if [[ ${rc} -eq 2 ]] && fw_expand_userfs; then
    echo -ne "retrying.."
    unzip_firmware "$1" "$2"
    rc=$?
  fi
  if [[ ${rc} -eq 2 ]]; then
    echo "ERROR: (not enough free space for unarchiving)"
  fi
  [[ ${rc} -eq 0 ]]
}

# decompress the gzip file $1 to the sparse file $2, retried once after
# expanding the userfs if it ran out of space. On a failure an error message
# is printed and 1 returned.
gunzip_firmware_retry()
{
  local err

  while true; do
    if err=$(set -o pipefail; { /bin/gzip -dc "$1" | write_sparse "$2"; } 2>&1); then
      return 0
    fi
    rm -f "$2"
    err="gunzip: $(log_excerpt "${err}") $(/bin/df -B1 "$(dirname "$2")" | tail -1 | awk '{ print $4 }') bytes free"
    case "${err}" in
      *"No space left"*)
        echo -ne "${err}, "
        if fw_expand_userfs; then
          echo -ne "retrying.."
          continue
        fi
        echo "ERROR: (not enough free space for unarchiving)"
        return 1
        ;;
    esac
    echo "ERROR: (${err})"
    return 1
  done
}

expand_userfs_to_max()
{
  local USER_DEV DISK_DEV SECTOR_SIZE DISK_SIZE_BYTES DISK_LAST_SECTOR
  local SFDISK_DUMP LINE_USER USER_START USER_SIZE USER_END FREE_SECTORS
  local USER_PARTNUM PARTED_ERR E2FSCK_RC E2FSCK_OUT RESIZE2FS_ERR RESIZE_THRESHOLD
  local PART_BYTES FS_BYTES RESIZE_PART

  USER_DEV=$(/sbin/blkid --label userfs 2>/dev/null || true)
  if [[ -z "${USER_DEV}" ]]; then
    echo "ERROR: (blkid userfs)"
    return 2
  fi

  DISK_DEV="/dev/$(lsblk -d -n -i -o PKNAME "${USER_DEV}")"
  if [[ "${DISK_DEV}" == "/dev/" ]] || [[ ! -b "${DISK_DEV}" ]]; then
    echo "ERROR: (cannot determine disk devnode for userfs)"
    return 2
  fi

  SECTOR_SIZE=$(/sbin/blockdev --getss "${DISK_DEV}" 2>/dev/null || echo 512)
  DISK_SIZE_BYTES=$(/sbin/blockdev --getsize64 "${DISK_DEV}" 2>/dev/null || true)
  if [[ -z "${DISK_SIZE_BYTES}" ]] || [[ "${DISK_SIZE_BYTES}" -le 0 ]] || [[ "${DISK_SIZE_BYTES}" -lt "${SECTOR_SIZE}" ]]; then
    echo "ERROR: (invalid disk size for ${DISK_DEV})"
    return 2
  fi
  DISK_LAST_SECTOR=$(((DISK_SIZE_BYTES / SECTOR_SIZE) - 1))

  SFDISK_DUMP=$(/sbin/sfdisk -d "${DISK_DEV}" 2>/dev/null || true)
  if [[ -z "${SFDISK_DUMP}" ]]; then
    echo "ERROR: (sfdisk -d)"
    return 2
  fi

  LINE_USER=$(echo "${SFDISK_DUMP}" | awk -v p="${USER_DEV}" '{ gsub(/\r/,"",$0); if (substr($0,1,length(p))==p) { print $0; exit } }')
  if [[ -z "${LINE_USER}" ]]; then
    echo "ERROR: (cannot parse userfs partition line)"
    return 2
  fi

  USER_START=$(printf '%s\n' "${LINE_USER}" | awk '
    { gsub(/\r/,"",$0); gsub(/,/,"",$0);
      for(i=1;i<=NF;i++){
        if($i=="start="){v=$(i+1); gsub(/[^0-9]/,"",v); print v; exit}
        if(index($i,"start=")==1){v=$i; sub("start=","",v); gsub(/[^0-9]/,"",v); print v; exit}
      }
    }')
  USER_SIZE=$(printf '%s\n' "${LINE_USER}" | awk '
    { gsub(/\r/,"",$0); gsub(/,/,"",$0);
      for(i=1;i<=NF;i++){
        if($i=="size="){v=$(i+1); gsub(/[^0-9]/,"",v); print v; exit}
        if(index($i,"size=")==1){v=$i; sub("size=","",v); gsub(/[^0-9]/,"",v); print v; exit}
      }
    }')
  if [[ -z "${USER_START}" ]] || [[ -z "${USER_SIZE}" ]]; then
    echo "ERROR: (invalid userfs geometry)"
    return 2
  fi

  USER_END=$((USER_START + USER_SIZE - 1))
  FREE_SECTORS=$((DISK_LAST_SECTOR - USER_END))
  RESIZE_THRESHOLD=2048

  # compare the filesystem with its partition: a partition that already reaches
  # the disk end but carries a smaller filesystem (a previous resize that was
  # cut short after resizepart) is only expanded with resize2fs
  PART_BYTES=$((USER_SIZE * SECTOR_SIZE))
  FS_BYTES=$(get_ext_fs_size "${USER_DEV}")
  RESIZE_PART=1
  if [[ "${FREE_SECTORS}" -le "${RESIZE_THRESHOLD}" ]]; then
    if [[ -n "${FS_BYTES}" ]] && [[ $((PART_BYTES - FS_BYTES)) -gt $((RESIZE_THRESHOLD * SECTOR_SIZE)) ]]; then
      RESIZE_PART=0
    else
      echo -ne "userfs already maxed, "
      return 1
    fi
  fi

  if [[ ${RESIZE_PART} -eq 1 ]]; then
    USER_PARTNUM=$(/bin/lsblk -n -o PARTN "${USER_DEV}" 2>/dev/null | head -n 1 | tr -d '[:space:]')
    if [[ -z "${USER_PARTNUM}" ]]; then
      # lsblk takes PARTN from udev; without udev properties sysfs has the number
      USER_PARTNUM=$(cat "/sys/class/block/$(basename "${USER_DEV}")/partition" 2>/dev/null | tr -d '[:space:]')
    fi
    if [[ -z "${USER_PARTNUM}" ]] || echo "${USER_PARTNUM}" | grep -q '[^0-9]'; then
      echo "ERROR: (cannot determine userfs part number)"
      return 2
    fi
    echo -ne "resize userfs to disk end, "
  else
    echo -ne "userfs partition already at disk end, grow filesystem (${FS_BYTES} -> ${PART_BYTES} bytes), "
  fi

  umount -f /userfs 2>/dev/null || true
  if grep -qs " /userfs " /proc/mounts; then
    echo "ERROR: (umount /userfs failed, still mounted)"
    return 2
  fi

  if [[ ${RESIZE_PART} -eq 1 ]]; then
    if ! PARTED_ERR=$(/usr/sbin/parted -s -f "${DISK_DEV}" resizepart "${USER_PARTNUM}" 100% 2>&1); then
      echo "ERROR: (resizepart userfs failed: ${PARTED_ERR})"
      mount -o rw /userfs 2>/dev/null || true
      return 2
    fi

    # set MBR disk signature in case we have a dos/mbr partitioning
    PTTYPE="$(/sbin/blkid -o value -s PTTYPE "${DISK_DEV}" 2>/dev/null || true)"
    case "${PTTYPE}" in
      dos)
        # MBR: required because parted resets disk signature, thus PARTUUID will be different
        echo -en '\xEF\xBE\xED\xDE' | /bin/dd of="${DISK_DEV}" conv=notrunc bs=1 seek=$((0x1B8)) 2>/dev/null
        ;;
      gpt)
        # GPT: not required; GPT-PARTUUID comes from unique partition GUID
        ;;
    esac

    # use partprobe to query for updated parttable
    partprobe "${DISK_DEV}" 2>/dev/null || true
  fi

  # preen first; errors preen refuses to fix on its own (rc bit 4, e.g. a
  # corrupted orphan list after a hard reboot with the userfs mounted
  # read-write) get a full run answering yes, and the update continues if that
  # leaves the filesystem clean. The exit code is a bit mask: an operational
  # error (8) or worse, e.g. I/O errors of a failing card, is not retried,
  # since -y would also answer "ignore error" and "force rewrite" with yes.
  # Both results go to the log. Only the tail of the output is kept: a badly
  # damaged filesystem can make e2fsck print a lot, and the recovery runs from
  # RAM. pipefail keeps the exit code of e2fsck, as tail exits with 0.
  E2FSCK_OUT=$(set -o pipefail; /sbin/e2fsck -pDf "${USER_DEV}" 2>&1 | tail -n 50)
  E2FSCK_RC=$?
  if [[ $((E2FSCK_RC & 4)) -ne 0 ]] && [[ ${E2FSCK_RC} -lt 8 ]]; then
    echo -ne "e2fsck -p rc=${E2FSCK_RC} ($(log_excerpt "${E2FSCK_OUT}")), retrying with e2fsck -fy, "
    E2FSCK_OUT=$(set -o pipefail; /sbin/e2fsck -fy "${USER_DEV}" 2>&1 | tail -n 50)
    E2FSCK_RC=$?
    if [[ ${E2FSCK_RC} -lt 4 ]]; then
      echo -ne "rc=${E2FSCK_RC} ($(log_excerpt "${E2FSCK_OUT}")), "
    fi
  fi
  if [[ ${E2FSCK_RC} -ge 4 ]]; then
    echo "ERROR: (e2fsck userfs failed rc=${E2FSCK_RC}: $(log_excerpt "${E2FSCK_OUT}"))"
    mount -o rw /userfs 2>/dev/null || true
    return 2
  fi

  if ! RESIZE2FS_ERR=$(/sbin/resize2fs "${USER_DEV}" 2>&1); then
    echo "ERROR: (resize2fs userfs failed: ${RESIZE2FS_ERR})"
    mount -o rw /userfs 2>/dev/null || true
    return 2
  fi

  if ! mount -o rw /userfs; then
    echo "ERROR: (mount /userfs)"
    return 2
  fi

  return 0
}

######
# function that is called to resize the rootfs partition
resize_rootfs()
{
  #
  # Implements resizing of the rootfs partition by shifting the userfs
  # filesystem (LABEL=userfs) to the right using e2image -O, then rewriting
  # the partition table accordingly.
  #
  # Assumptions (OpenCCU default):
  #   LABEL=bootfs, LABEL=rootfs, LABEL=userfs
  #   MBR label-id is fixed to 0xdeedbeef, GPT label-id is DEEDBEEF-0000-0000-0000-000000000000 (PARTUUID stability)
  #
  # Parameters:
  #   $1: current size in bytes
  #   $2: desired size in bytes
  #

  local SRC_SIZE=${1}  # bytes
  local DST_SIZE=${2}  # bytes
  local BOOT_DEV ROOT_DEV USER_DEV DISK_DEV SECTOR_SIZE SFDISK_DUMP
  local LINE_BOOT LINE_ROOT LINE_USER
  local BOOT_START BOOT_SIZE BOOT_TYPE
  local ROOT_START ROOT_SIZE ROOT_TYPE
  local USER_START USER_SIZE USER_TYPE
  local USER_END NEW_ROOT_SIZE NEW_ROOT_END NEW_USER_START SHIFT_SECTORS
  local NEW_USER_SIZE SFDISK_RC
  local SHIFT_BYTES OLD_USER_BYTES MAX_FS_BYTES
  local FS_BLKSZ MIN_BLKS MAX_BLKS MARGIN_BLKS TARGET_BLKS
  local OLD_USER_OFFSET NEW_USER_OFFSET
  local E2FSCK_RC E2FSCK_USER_RC
  local LABEL_TYPE LABEL_ID FIRST_LBA
  local BOOT_UUID BOOT_NAME BOOT_ATTRS
  local ROOT_UUID ROOT_NAME ROOT_ATTRS
  local USER_UUID USER_NAME USER_ATTRS
  if [[ -z "${SRC_SIZE}" ]] || [[ -z "${DST_SIZE}" ]] || \
     [[ "${SRC_SIZE}" -le 0 ]] || [[ "${DST_SIZE}" -le 0 ]]; then
    echo "ERROR: (invalid resize_rootfs arguments: src=${SRC_SIZE} dst=${DST_SIZE})"
    return 1
  fi

  # Resolve devnodes by LABEL
  BOOT_DEV=$(/sbin/blkid --label bootfs 2>/dev/null || true)
  ROOT_DEV=$(/sbin/blkid --label rootfs 2>/dev/null || true)
  USER_DEV=$(/sbin/blkid --label userfs 2>/dev/null || true)
  if [[ -z "${BOOT_DEV}" ]] || [[ -z "${ROOT_DEV}" ]] || [[ -z "${USER_DEV}" ]]; then
    echo "ERROR: (blkid labels)"
    return 1
  fi

  echo -ne "${ROOT_DEV}: ${SRC_SIZE} => ${DST_SIZE}, "

  if [[ ${DST_SIZE} -gt ${SRC_SIZE} ]]; then
    echo -ne "enlarge, "
  elif [[ ${DST_SIZE} -lt ${SRC_SIZE} ]]; then
    echo -ne "reduce, "
  else
    echo "no change"
    return 0
  fi

  # unmount (do not abort if already unmounted)
  umount -f /bootfs 2>/dev/null || true
  umount -f /rootfs 2>/dev/null || true
  umount -f /userfs 2>/dev/null || true

  # determine parent disk (handles /dev/mmcblk0p2 and /dev/nvme0n1p3)
  DISK_DEV="/dev/$(lsblk -d -n -i -o PKNAME "${ROOT_DEV}")"
  if [[ "${DISK_DEV}" == "/dev/" ]] || [[ ! -b "${DISK_DEV}" ]]; then
    echo "ERROR: (cannot determine disk devnode)"
    return 1
  fi

  # sector size (default 512)
  SECTOR_SIZE=$(/sbin/blockdev --getss "${DISK_DEV}" 2>/dev/null || echo 512)

  # DST_SIZE must be sector-aligned (it should be, as it comes from fdisk/stat)
  if [[ $((DST_SIZE % SECTOR_SIZE)) -ne 0 ]]; then
    echo "ERROR: (DST_SIZE not sector aligned: ${DST_SIZE} % ${SECTOR_SIZE})"
    return 1
  fi

  SFDISK_DUMP=$(/sbin/sfdisk -d "${DISK_DEV}" 2>/dev/null)
  if [[ -z "${SFDISK_DUMP}" ]]; then
    echo "ERROR: (sfdisk -d)"
    return 1
  fi

  # Detect partition table type (dos or gpt) and label-id
  LABEL_TYPE=$(echo "${SFDISK_DUMP}" | awk '/^label:/ {print $2; exit}')
  LABEL_ID=$(echo "${SFDISK_DUMP}" | awk '/^label-id:/ {print $2; exit}')
  FIRST_LBA=$(echo "${SFDISK_DUMP}" | awk '/^first-lba:/ {print $2; exit}')

  # Validate that the disk uses the fixed OpenCCU label-id (MBR: 0xdeedbeef, GPT: DEEDBEEF-0000-0000-0000-000000000000)
  if ! echo "${SFDISK_DUMP}" | grep -E -i -q '^label-id: (0xdeedbeef|deedbeef-0000-0000-0000-000000000000)'; then
    echo "ERROR: (disk label-id is not OpenCCU-standard, not an OpenCCU disk)"
    return 1
  fi

  _get_line() {
    local dev=${1}
    echo "${SFDISK_DUMP}" | awk -v p="${dev}" '{ gsub(/\r/,"",$0); if (substr($0,1,length(p))==p) { print $0; exit } }'
  }
  _get_num() {
    local line=${1}
    local key=${2}
    printf '%s\n' "${line}" | awk -v k="${key}" '
      { gsub(/\r/,"",$0); gsub(/,/,"",$0);
        for(i=1;i<=NF;i++){
          if($i==k"="){v=$(i+1); gsub(/[^0-9]/,"",v); print v; exit}
          if(index($i,k"=")==1){v=$i; sub(k"=","",v); gsub(/[^0-9]/,"",v); print v; exit}
        }
      }'
  }
  _get_type() {
    local line=${1}
    printf '%s\n' "${line}" | awk '
      { gsub(/\r/,"",$0); gsub(/,/,"",$0);
        for(i=1;i<=NF;i++){
          if($i=="type="){v=$(i+1); gsub(/[^0-9A-Fa-f-]/,"",v); print v; exit}
          if(index($i,"type=")==1){v=$i; sub("type=","",v); gsub(/[^0-9A-Fa-f-]/,"",v); print v; exit}
        }
      }'
  }
  _get_uuid() {
    local line=${1}
    printf '%s\n' "${line}" | awk '
      { gsub(/\r/,"",$0); gsub(/,/,"",$0);
        for(i=1;i<=NF;i++){
          if(index($i,"uuid=")==1){v=$i; sub("uuid=","",v); print v; exit}
        }
      }'
  }
  _get_name() {
    local line=${1}
    printf '%s\n' "${line}" | awk '
      { gsub(/\r/,"",$0); gsub(/,/,"",$0);
        for(i=1;i<=NF;i++){
          if(index($i,"name=")==1){v=$i; sub("name=","",v); print v; exit}
        }
      }'
  }
  _get_attrs() {
    local line=${1}
    printf '%s\n' "${line}" | awk '
      { gsub(/\r/,"",$0); gsub(/,/,"",$0);
        for(i=1;i<=NF;i++){
          if(index($i,"attrs=")==1){v=$i; sub("attrs=","",v); print v; exit}
        }
      }'
  }
  _write_sfdisk() {
    local _nrs=${1} _ust=${2} _usz=${3}
    local _boot_line _root_line _user_line
    if [[ "${LABEL_TYPE}" == "gpt" ]]; then
      _boot_line="${BOOT_DEV} : start=${BOOT_START}, size=${BOOT_SIZE}, type=${BOOT_TYPE}, uuid=${BOOT_UUID}, name=${BOOT_NAME}"
      [[ -n "${BOOT_ATTRS}" ]] && _boot_line="${_boot_line}, attrs=${BOOT_ATTRS}"
      _root_line="${ROOT_DEV} : start=${ROOT_START}, size=${_nrs}, type=${ROOT_TYPE}, uuid=${ROOT_UUID}, name=${ROOT_NAME}"
      [[ -n "${ROOT_ATTRS}" ]] && _root_line="${_root_line}, attrs=${ROOT_ATTRS}"
      _user_line="${USER_DEV} : start=${_ust}, size=${_usz}, type=${USER_TYPE}, uuid=${USER_UUID}, name=${USER_NAME}"
      [[ -n "${USER_ATTRS}" ]] && _user_line="${_user_line}, attrs=${USER_ATTRS}"
      printf 'label: gpt\nlabel-id: %s\ndevice: %s\nunit: sectors\nsector-size: %s\nfirst-lba: %s\n\n%s\n%s\n%s\n' \
        "${LABEL_ID}" "${DISK_DEV}" "${SECTOR_SIZE}" "${FIRST_LBA}" \
        "${_boot_line}" "${_root_line}" "${_user_line}" | /sbin/sfdisk "${DISK_DEV}"
    else
      /sbin/sfdisk "${DISK_DEV}" <<EOF
label: dos
label-id: 0xdeedbeef
device: ${DISK_DEV}
unit: sectors
sector-size: ${SECTOR_SIZE}

${BOOT_DEV} : start=${BOOT_START}, size=${BOOT_SIZE}, type=${BOOT_TYPE}, bootable
${ROOT_DEV} : start=${ROOT_START}, size=${_nrs}, type=${ROOT_TYPE}
${USER_DEV} : start=${_ust}, size=${_usz}, type=${USER_TYPE}
EOF
    fi
  }

  LINE_BOOT=$(_get_line "${BOOT_DEV}")
  LINE_ROOT=$(_get_line "${ROOT_DEV}")
  LINE_USER=$(_get_line "${USER_DEV}")
  if [[ -z "${LINE_BOOT}" ]] || [[ -z "${LINE_ROOT}" ]] || [[ -z "${LINE_USER}" ]]; then
    echo "ERROR: (cannot parse sfdisk lines)"
    return 1
  fi

  BOOT_START=$(_get_num "${LINE_BOOT}" start)
  BOOT_SIZE=$(_get_num "${LINE_BOOT}" size)
  BOOT_TYPE=$(_get_type "${LINE_BOOT}")

  ROOT_START=$(_get_num "${LINE_ROOT}" start)
  ROOT_SIZE=$(_get_num "${LINE_ROOT}" size)
  ROOT_TYPE=$(_get_type "${LINE_ROOT}")

  USER_START=$(_get_num "${LINE_USER}" start)
  USER_SIZE=$(_get_num "${LINE_USER}" size)
  USER_TYPE=$(_get_type "${LINE_USER}")

  # For GPT: extract per-partition uuid, name, and optional attrs
  if [[ "${LABEL_TYPE}" == "gpt" ]]; then
    BOOT_UUID=$(_get_uuid "${LINE_BOOT}")
    BOOT_NAME=$(_get_name "${LINE_BOOT}")
    BOOT_ATTRS=$(_get_attrs "${LINE_BOOT}")
    ROOT_UUID=$(_get_uuid "${LINE_ROOT}")
    ROOT_NAME=$(_get_name "${LINE_ROOT}")
    ROOT_ATTRS=$(_get_attrs "${LINE_ROOT}")
    USER_UUID=$(_get_uuid "${LINE_USER}")
    USER_NAME=$(_get_name "${LINE_USER}")
    USER_ATTRS=$(_get_attrs "${LINE_USER}")
  fi

  if [[ -z "${ROOT_START}" ]] || [[ -z "${ROOT_SIZE}" ]] || [[ -z "${USER_START}" ]] || [[ -z "${USER_SIZE}" ]]; then
    echo "ERROR: (invalid partition geometry)"
    return 1
  fi

  if [[ -z "${BOOT_START}" ]] || [[ -z "${BOOT_SIZE}" ]] || \
     [[ -z "${BOOT_TYPE}" ]] || [[ -z "${ROOT_TYPE}" ]] || [[ -z "${USER_TYPE}" ]]; then
    echo "ERROR: (invalid partition type/geometry for boot or type fields)"
    return 1
  fi

  USER_END=$((USER_START + USER_SIZE - 1))

  NEW_ROOT_SIZE=$((DST_SIZE / SECTOR_SIZE))
  NEW_ROOT_END=$((ROOT_START + NEW_ROOT_SIZE - 1))
  NEW_USER_START=$((NEW_ROOT_END + 1))
  SHIFT_SECTORS=$((NEW_USER_START - USER_START))

  # Default: keep userfs at its current size (overridden when shift > 0)
  NEW_USER_SIZE=${USER_SIZE}

  # If shrinking rootfs would require a left-move of userfs, we keep userfs
  # unchanged and accept a gap (safe, sufficient for smaller images).
  if [[ ${SHIFT_SECTORS} -lt 0 ]]; then
    echo -ne "no userfs shift needed (gap), "

    # Now shrink only the rootfs partition; keep userfs partition unchanged (gap remains).
    _write_sfdisk "${NEW_ROOT_SIZE}" "${USER_START}" "${USER_SIZE}"
    SFDISK_RC=$?
    if [[ ${SFDISK_RC} -ne 0 ]]; then
      echo "ERROR: (sfdisk rewrite)"
      return 1
    fi
    partprobe "${DISK_DEV}" 2>/dev/null || true

    # Final fresh mkfs because rootfs content will anyway be replaced next
    mkfs.ext4 -F -L rootfs -I 256 -E lazy_itable_init=0,lazy_journal_init=0 "${ROOT_DEV}" || { echo "ERROR: (mkfs.ext4 rootfs)"; return 1; }

    mount /bootfs       || { echo "ERROR: (mount /bootfs)"; return 1; }
    mount /rootfs       || { echo "ERROR: (mount /rootfs)"; return 1; }
    mount -o rw /userfs || { echo "ERROR: (mount /userfs)"; return 1; }

    echo "OK"
    return 0

  fi

  # check if we need to realign userfs
  if [[ ${SHIFT_SECTORS} -gt 0 ]]; then
    # rootfs grow => move userfs right by SHIFT_SECTORS
    SHIFT_BYTES=$((SHIFT_SECTORS * SECTOR_SIZE))
    NEW_USER_SIZE=$((USER_END - NEW_USER_START + 1))
    if [[ ${NEW_USER_SIZE} -le 0 ]]; then
      echo "ERROR: (not enough space: userfs would become <= 0)"
      return 1
    fi

    echo -ne "move userfs +${SHIFT_SECTORS} sectors, "
    e2fsck -f -y "${USER_DEV}" >/dev/null 2>&1
    E2FSCK_RC=$?
    if [[ ${E2FSCK_RC} -ge 4 ]]; then
      echo "ERROR: (userfs requires manual fsck before resize, e2fsck rc=${E2FSCK_RC})"
      return 1
    fi

    # --- Pre-check: ensure userfs can be shrunk enough before we attempt a move ---
    # We must satisfy two constraints BEFORE rewriting the partition table:
    #   (1) Filesystem size must be <= (old userfs partition bytes - SHIFT_BYTES)
    #   (2) Filesystem size must be >= the ext4 minimum size (resize2fs -P)
    # If this is not possible, abort early so we do NOT end up with an invalid userfs.

    # ext4 block size (bytes)
    FS_BLKSZ=$(/sbin/dumpe2fs -h "${USER_DEV}" 2>/dev/null | awk -F: '/Block size:/ {gsub(/ /,"",$2); print $2; exit}')
    [[ -n "${FS_BLKSZ}" ]] || FS_BLKSZ=4096

    # ext4 minimum blocks
    MIN_BLKS=$(resize2fs -P "${USER_DEV}" 2>/dev/null | awk '{print $NF}' | tail -1)
    if [[ -z "${MIN_BLKS}" ]]; then
      echo "ERROR: (cannot determine userfs minimum size via resize2fs -P)"
      return 1
    fi

    # Maximum filesystem blocks we can keep so the FS fits *after* shifting right by SHIFT_BYTES
    OLD_USER_BYTES=$((USER_SIZE * SECTOR_SIZE))
    MAX_FS_BYTES=$((OLD_USER_BYTES - SHIFT_BYTES))
    if [[ ${MAX_FS_BYTES} -le 0 ]]; then
      echo "ERROR: (shift too large for userfs device)"
      return 1
    fi
    MAX_BLKS=$((MAX_FS_BYTES / FS_BLKSZ))

    if [[ ${MAX_BLKS} -lt ${MIN_BLKS} ]]; then
      echo "ERROR: (userfs cannot be shrunk enough: min=${MIN_BLKS} blks, max=${MAX_BLKS} blks)"
      echo "ERROR: (aborting without rewriting partition table)"
      return 1
    fi

    # Keep a small margin (in filesystem blocks) to avoid edge rounding issues.
    # 1024 blocks @4KiB = 4MiB.
    MARGIN_BLKS=1024
    TARGET_BLKS=${MAX_BLKS}
    if [[ ${TARGET_BLKS} -gt ${MARGIN_BLKS} ]]; then
      TARGET_BLKS=$((TARGET_BLKS - MARGIN_BLKS))
    fi
    if [[ ${TARGET_BLKS} -lt ${MIN_BLKS} ]]; then
      TARGET_BLKS=${MIN_BLKS}
    fi

    # Defensive second fsck right before shrinking to avoid resize2fs precondition failures.
    e2fsck -f -y "${USER_DEV}" >/dev/null 2>&1
    E2FSCK_RC=$?
    if [[ ${E2FSCK_RC} -ge 4 ]]; then
      echo "ERROR: (userfs requires manual fsck before resize, second e2fsck rc=${E2FSCK_RC})"
      return 1
    fi

    resize2fs -p "${USER_DEV}" "${TARGET_BLKS}" || { echo "ERROR: (resize2fs userfs)"; return 1; }
    OLD_USER_OFFSET=$((USER_START * SECTOR_SIZE))
    NEW_USER_OFFSET=$((NEW_USER_START * SECTOR_SIZE))
    sync
    e2image -ra -p -o "${OLD_USER_OFFSET}" -O "${NEW_USER_OFFSET}" "${DISK_DEV}" || { echo "ERROR: (e2image move userfs)"; return 1; }
    sync
  else
    echo -ne "userfs already aligned, "
  fi

  _write_sfdisk "${NEW_ROOT_SIZE}" "${NEW_USER_START}" "${NEW_USER_SIZE}"
  SFDISK_RC=$?
  if [[ ${SFDISK_RC} -ne 0 ]]; then
    echo "ERROR: (sfdisk rewrite)"
    return 1
  fi

  partprobe "${DISK_DEV}" 2>/dev/null || true

  # Fresh mkfs because rootfs content will anyway be replaced in fwinstall()
  mkfs.ext4 -F -L rootfs -I 256 -E lazy_itable_init=0,lazy_journal_init=0 "${ROOT_DEV}" || { echo "ERROR: (mkfs.ext4 rootfs)"; return 1; }

  e2fsck -f -y "${USER_DEV}" >/dev/null 2>&1
  E2FSCK_USER_RC=$?
  if [[ ${E2FSCK_USER_RC} -ge 4 ]]; then
    echo "ERROR: (userfs inconsistent after move, manual fsck required, rc=${E2FSCK_USER_RC})"
    return 1
  fi
  if ! resize2fs -p "${USER_DEV}"; then
    echo "WARNING: (resize2fs expand userfs failed on ${USER_DEV}; run e2fsck/resize2fs manually, userfs may be smaller than partition)"
  fi

  # re-mount stuff again
  mount /bootfs       || { echo "ERROR: (mount /bootfs)"; return 1; }
  mount /rootfs       || { echo "ERROR: (mount /rootfs)"; return 1; }
  mount -o rw /userfs || { echo "ERROR: (mount /userfs)"; return 1; }

  echo "OK"

  return 0
}

# true when the directory holding $1 resolves (symlinks followed) to an
# upload directory or a directory below it
# shellcheck disable=SC2329 # only called from on_exit
fw_in_upload_dir()
{
  local parent root
  parent=$(readlink -f "$(dirname "$1")" 2>/dev/null) || return 1
  [[ -n "${parent}" ]] || return 1
  for root in /usr/local/tmp /userfs/tmp; do
    root=$(readlink -f "${root}" 2>/dev/null) || continue
    [[ -n "${root}" ]] && [[ "${root}" != "/" ]] || continue
    case "${parent}/" in
      "${root}"/*)
        return 0
        ;;
    esac
  done
  return 1
}

# what every EXIT trap runs: the lock goes, and an uploaded file that fwprepare
# did not get through (FWPREPARE_FILE stays set until it succeeds) is removed
# together with its extraction directory, so that a failed update does not
# leave a firmware-sized file on the userfs that only blocks the next attempt.
# Only below the upload directory (/usr/local/tmp, which is /userfs/tmp here):
# never for a path with a ".." component, and only when the directories holding
# the file and its -dir resolve (symlinks followed) to that directory or one
# below it.
# shellcheck disable=SC2329,SC2317 # only called from the EXIT traps
on_exit()
{
  if [[ -n "${FWPREPARE_FILE}" ]]; then
    case "${FWPREPARE_FILE}" in
      */../*|*/..)
        # a path that leaves the upload directory is never removed
        ;;
      /usr/local/tmp/?*|/userfs/tmp/?*)
        # each target is checked on its own: for a path ending in "/", the
        # -dir target lies in a different directory than the file
        if fw_in_upload_dir "${FWPREPARE_FILE}" &&
           fw_in_upload_dir "${FWPREPARE_FILE}-dir"; then
          rm -rf "${FWPREPARE_FILE}-dir" 2>/dev/null
          rm -f "${FWPREPARE_FILE}" 2>/dev/null
          echo "(the uploaded file ${FWPREPARE_FILE} removed after the failure)<br/>"
        fi
        ;;
    esac
    FWPREPARE_FILE=""
  fi
  rm -f /tmp/.runningFirmwareUpdate
  if [[ "${RECOVERY_LOCK_OWNER}" == "1" ]]; then
    recovery_unlock
  fi
}

# user files on the bootfs that a firmware update overwriting the bootfs keeps:
# the files in BOOTFS_PRESERVE are always restored, the ones in
# BOOTFS_PRESERVE_UNSHIPPED only if the new bootfs brings no such file itself
# (the images of e.g. the ODROID boards and the Tinker Board 2 ship their own
# bootEnv.txt with the defaults of the new release, which are kept then)
BOOTFS_MNT=/bootfs
BOOTFS_BACKUP_DIR=/tmp
BOOTFS_PRESERVE="extraconfig.txt"
BOOTFS_PRESERVE_UNSHIPPED="bootEnv.txt"
BOOTFS_BACKUPS=""

# copy the user files of the mounted bootfs to BOOTFS_BACKUP_DIR and remember
# the ones saved in BOOTFS_BACKUPS
backup_bootfs_files()
{
  local file
  BOOTFS_BACKUPS=""
  for file in ${BOOTFS_PRESERVE} ${BOOTFS_PRESERVE_UNSHIPPED}; do
    if [[ ! -f "${BOOTFS_MNT}/${file}" ]]; then
      echo "INFO: no ${file} found on bootfs, nothing to preserve<br/>"
      continue
    fi
    echo -ne "Backing up ${file}... "
    if cp "${BOOTFS_MNT}/${file}" "${BOOTFS_BACKUP_DIR}/${file}.bak"; then
      echo "OK<br/>"
      BOOTFS_BACKUPS="${BOOTFS_BACKUPS} ${file}"
    else
      echo "WARNING: backup of ${file} failed, file will not be preserved<br/>"
    fi
  done
}

# copy the files saved by backup_bootfs_files to the new bootfs, which is
# mounted read-only and left mounted read-only
restore_bootfs_files()
{
  local file backup
  for file in ${BOOTFS_BACKUPS}; do
    backup="${BOOTFS_BACKUP_DIR}/${file}.bak"
    [[ -f "${backup}" ]] || continue
    case " ${BOOTFS_PRESERVE_UNSHIPPED} " in
      *" ${file} "*)
        if [[ -e "${BOOTFS_MNT}/${file}" ]]; then
          echo "INFO: new bootfs ships its own ${file}, previous one not restored<br/>"
          rm -f "${backup}"
          continue
        fi
        ;;
    esac
    echo -ne "Restoring ${file}... "
    if mount -o remount,rw "${BOOTFS_MNT}" && \
       cp "${backup}" "${BOOTFS_MNT}/${file}" && \
       chmod 0644 "${BOOTFS_MNT}/${file}" && \
       mount -o remount,ro "${BOOTFS_MNT}"; then
      echo "OK<br/>"
      rm -f "${backup}"
    else
      echo "WARNING: restore of ${file} failed, backup remains at ${backup} for manual recovery<br/>"
      mount -o remount,ro "${BOOTFS_MNT}" 2>/dev/null || true
    fi
  done
  BOOTFS_BACKUPS=""
}

######
# function that is called with the filename containing
# the firmware update either archived or unarchived.
fwprepare()
{
  filename=${1}
  FWPREPARE_FILE="${filename}"
  USERFS_EXPANDED=""

  echo -ne "[1/7] Checking uploaded data... "
  # check if filename exists
  if [[ ! -f "${filename}" ]]; then
    echo "ERROR: ('${filename}' does not exist)"
    exit 1
  fi

  # check file size to be > 0
  FILESIZE=$(stat -c%s "${filename}" 2>/dev/null)
  if [[ -z "${FILESIZE}" ]] || [[ "${FILESIZE}" -le 0 ]]; then
    echo "ERROR: (filesize: ${FILESIZE})"
    exit 1
  fi
  echo "${FILESIZE} bytes received, OK<br/>"

  ########
  # calculate/output sha256 checksum of uploaded data
  echo -ne "[2/7] Calculating SHA256 checksum..."

  # start a progress bar outputing dots every few seconds
  awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
  PROGRESS_PID=$!
  # shellcheck disable=SC2064
  trap "kill ${PROGRESS_PID}; on_exit" EXIT

  if ! CHKSUM=$(/usr/bin/sha256sum "${filename}" 2>/dev/null) || [[ -z "${CHKSUM}" ]]; then
    echo "ERROR: (sha256sum)"
    exit 1
  fi
  # stop the progress output
  kill ${PROGRESS_PID} && trap "on_exit" EXIT

  echo "$(echo "${CHKSUM}" | awk '{ print $1 }')<br/>"

  ########
  # create tmpdir and output available disk space
  echo -ne "[3/7] Checking free disk space... "
  TMPDIR="${filename}-dir"
  rm -rf "${TMPDIR}"
  if ! mkdir -p "${TMPDIR}"; then
    echo "ERROR: (mkdir tmpdir)"
    exit 1
  fi

  # output
  AVAILSPACE=$(/bin/df -B1 "${TMPDIR}" | tail -1 | awk '{ print $4 }')
  echo -ne "${AVAILSPACE} bytes, "

  # check if > 0 bytes available
  if [[ -z "${AVAILSPACE}" ]] || [[ "${AVAILSPACE}" -le 0 ]]; then
    echo "ERROR: not enough disk space available!"
    exit 1
  fi
  echo "OK<br/>"

  ########
  # create tmpdir and output available disk space
  echo -ne "[4/7] Checking storage performance..."

  # start a progress bar outputing dots every few seconds
  awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
  PROGRESS_PID=$!
  # shellcheck disable=SC2064
  trap "kill ${PROGRESS_PID}; on_exit" EXIT

  # run the file i/o test using 'fio' which emulates a
  # Apps Class A1 performance test
  if ! RES=$(/usr/bin/fio --output-format=terse --max-jobs=4 /usr/share/agnostics/sd_bench.fio | cut -f 3,7,8,48,49 -d";" -) || [[ -z "${RES}" ]]; then
    echo "WARNING: performance test failed"
    # stop the progress output
    kill ${PROGRESS_PID} && trap "on_exit" EXIT
  else
    # stop the progress output
    kill ${PROGRESS_PID} && trap "on_exit" EXIT
    rm -f /usr/local/tmp/sd.test.file

    swri=$(echo "${RES}" | head -n 2 | tail -n 1 | cut -d ";" -f 4)
    swrimb=$(echo "${swri}" | awk '{printf "%.2f",($1/1000)}')
    rwri=$(echo "$RES" | head -n 3 | tail -n 1 | cut -d ";" -f 5)
    rrea=$(echo "$RES" | head -n 4 | tail -n 1 | cut -d ";" -f 3)
    pass=0

    # sequential write check
    echo -ne "sequential write: ${swrimb} MB/s"
    if [[ "${swri}" -lt 10000 ]]; then
      echo -ne " (WARN! < 10.0 MB/s), "
      pass=1
    else
      echo -ne " (OK: > 10.0 MB/s), "
    fi

    # random write check
    echo -ne "random write: ${rwri} IOPS"
    if [[ "${rwri}" -lt 500 ]]; then
      echo -ne " (WARN! < 500 IOPS), "
      pass=1
    else
      echo -ne " (OK: > 500 IOPS), "
    fi

    # random read check
    echo -ne "random read: ${rrea} IOPS"
    if [[ "${rrea}" -lt 1500 ]]; then
      echo -ne " (WARN! < 1500 IOPS), "
      pass=1
    else
      echo -ne " (OK: > 1500 IOPS), "
    fi

    # final pass check
    if [[ "${pass}" -eq 0 ]]; then
      echo "PASSED<br/>"
    else
      echo "WARNING: Update process will take considerable time!<br/>"
    fi

  fi

  ########
  # check if file is a valid firmware update/recovery file
  echo -ne "[5/7] Preparing uploaded data... "

  FILETYPE=""

  # check for gzip compressed rootfs.ext4
  if [[ -z "${FILETYPE}" ]]; then
    if echo "${filename}" | grep -E -q '\.ext4\.gz$'; then
      echo -ne "rootfs ext4.gz identified, validating, "

      # check if unarchived size is < available space or we abort right away!
      # The rootfs image is written as sparse file, thus it requires less
      # space than its uncompressed size.
      REQSIZE=$(get_gzip_uncompressed_size "${filename}")
      if [[ -z "${REQSIZE}" ]] || [[ "${REQSIZE}" -le 0 ]]; then
        echo "ERROR: ${REQSIZE} bytes required!"
        exit 1
      fi
      REQSIZE=$(get_sparse_required_size "${FILESIZE}" "${REQSIZE}")
      if [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
        echo -ne "insufficient free space, "
        fw_expand_userfs
      fi
      if [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
        echo "ERROR: ${REQSIZE} bytes required!"
        exit 1
      fi

      # start unarchiving
      echo -ne "unarchiving.."

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # write the rootfs image as sparse file (unused filesystem blocks
      # are not allocated)
      if ! gunzip_firmware_retry "${filename}" "${TMPDIR}/rootfs.ext4"; then
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} 2>/dev/null || true
      trap "on_exit" EXIT

      echo -ne " $(stat -c%s "${TMPDIR}/rootfs.ext4") bytes ($(get_alloc_size "${TMPDIR}/rootfs.ext4") bytes allocated), "

      # the uncompressed file must be a valid rootfs ext4 filesystem
      if ! /usr/bin/file -b "${TMPDIR}/rootfs.ext4" | grep -E -q "ext4 filesystem.*rootfs"; then
        echo "ERROR: (.ext4.gz payload is not a rootfs ext4 image)"
        exit 1
      fi
      if ! /sbin/e2fsck -nf "${TMPDIR}/rootfs.ext4" 2>/dev/null >/dev/null; then
        echo "ERROR: (e2fsck)"
        exit 1
      fi

      rm -f "${filename}"
      FILETYPE="ext4"
    fi
  fi

  # check for tar.gz or .tar
  if [[ -z "${FILETYPE}" ]]; then
    if /usr/bin/file -b "${filename}" | grep -E -q "(gzip compressed|tar archive)"; then
      echo -ne "tar identified, "

      # check if unarchived size is < available space or we abort right away!
      REQSIZE=$(/bin/tar -tvzf "${filename}" | awk '{s+=$3} END{print s}')
      if [[ -z "${REQSIZE}" ]] || [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
        echo "ERROR: ${REQSIZE} bytes required!"
        exit 1
      fi

      # start unarchiving
      echo -ne "unarchiving.."

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # unarchive the tar
      if ! /bin/tar -C "${TMPDIR}" --warning=no-timestamp --no-same-owner -xmf "${filename}"; then
        echo "ERROR: (untar)"
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} && trap "on_exit" EXIT

      rm -f "${filename}"

      FILETYPE="tar"
    fi
  fi

  # check for .zip
  if [[ -z "${FILETYPE}" ]]; then
    if /usr/bin/file -b "${filename}" | grep -q "Zip archive data"; then
      echo -ne "zip identified, "

      # check if unarchived size is < available space or we abort right away!
      # A disk image in the zip is unarchived as sparse file, thus it
      # requires less space than its full size.
      REQSIZE=$(get_zip_required_size "${filename}")
      if [[ -z "${REQSIZE}" ]] || [[ "${REQSIZE}" -le 0 ]]; then
        echo "ERROR: ${REQSIZE} bytes required!"
        exit 1
      fi
      if [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
        echo -ne "insufficient free space, "
        fw_expand_userfs
      fi
      if [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
        echo "ERROR: ${REQSIZE} bytes required!"
        exit 1
      fi

      # start unarchiving
      echo -ne "unarchiving.."

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # unarchive the zip (a disk image as sparse file)
      if ! unzip_firmware_retry "${filename}" "${TMPDIR}"; then
        exit 1
      fi
      kill ${PROGRESS_PID} 2>/dev/null || true

      # use the first found *.img as the image file we analyze regarding
      # potential re-partitioning.
      PRE_IMG=""
      for f in "${TMPDIR}"/*.img; do
        [[ -f "${f}" ]] || break
        PRE_IMG="${f}"
        break
      done

      if [[ -n "${PRE_IMG}" ]]; then
        # Determine if rootfs resize would be needed by comparing current rootfs partition
        # size with the rootfs partition size inside the new image.
        ROOTFS_DEV=$(/sbin/blkid --label rootfs 2>/dev/null || true)
        if [[ -n "${ROOTFS_DEV}" ]]; then
          ROOTFS_SIZE=$(/sbin/blockdev --getsize64 "${ROOTFS_DEV}" 2>/dev/null || true)
        else
          ROOTFS_SIZE=""
        fi

        if [[ -n "${ROOTFS_SIZE}" ]]; then
          # Determine rootfs partition size inside image using parted machine-readable output
          # parted -sm format: number:start:end:size:filesystem:name:flags
          ROOTFS_IMG_SIZE=$(/usr/sbin/parted -sm "${PRE_IMG}" unit B print 2>/dev/null | \
            awk -F: '$1=="2" { gsub(/B$/,"",$4); print $4; exit }')

          # If resize is needed (image rootfs larger/smaller)
          if [[ -n "${ROOTFS_IMG_SIZE}" ]]; then

            # if image rootfs is larger remove extracted img now to free userfs space
            # and perform resize BEFORE fully unpacking the zip.
            #
            # IMPORTANT:
            # If a rootfs resize is required (rootfs in image larger than current rootfs),
            # we must avoid filling userfs by fully unpacking the zip first, because that
            # could prevent shrinking userfs. Therefore, once we identified such a
            # required userfs shrinking we remove TMPDIR later on and do a re-unzipping
            # accordingly and continue.
            if [[ "${ROOTFS_IMG_SIZE}" -gt "${ROOTFS_SIZE}" ]]; then
              rm -rf "${TMPDIR}" 2>/dev/null || true
              sync 2>/dev/null || true

              echo -ne "resize rootfs, "
              if ! resize_rootfs "${ROOTFS_SIZE}" "${ROOTFS_IMG_SIZE}"; then
                echo "ERROR: (resize_rootfs)<br/>"
                exit 1
              fi

              #############################
              # now unarchive once again
              if ! mkdir -p "${TMPDIR}"; then
                echo "ERROR: (mkdir tmpdir after resize)"
                exit 1
              fi

              # check available space again
              AVAILSPACE=$(/bin/df -B1 "${TMPDIR}" | tail -1 | awk '{ print $4 }')
              echo -ne "${AVAILSPACE} bytes available, "
              if [[ -z "${REQSIZE}" ]] || [[ "${REQSIZE}" -ge "${AVAILSPACE}" ]]; then
                echo "ERROR: ${REQSIZE} bytes required!"
                exit 1
              fi

              echo -ne "re-unarchiving.."
              # restart progress indicator
              awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
              PROGRESS_PID=$!
              # shellcheck disable=SC2064
              trap "kill ${PROGRESS_PID}; on_exit" EXIT
              # unarchive the zip once more (a disk image as sparse file)
              if ! unzip_firmware_retry "${filename}" "${TMPDIR}"; then
                exit 1
              fi
              kill ${PROGRESS_PID} 2>/dev/null || true
            elif [[ "${ROOTFS_IMG_SIZE}" -lt "${ROOTFS_SIZE}" ]]; then
              # if image rootfs is smaller we just shrink the rootfs fs and
              # partition but keep userfs untouched.
              sync 2>/dev/null || true
              echo -ne "resize rootfs, "
              if ! resize_rootfs "${ROOTFS_SIZE}" "${ROOTFS_IMG_SIZE}"; then
                echo "ERROR: (resize_rootfs)<br/>"
                exit 1
              fi
            fi
          fi
        fi
      fi

      # stop the progress output (may already be stopped on resize paths)
      kill ${PROGRESS_PID} 2>/dev/null || true
      trap "on_exit" EXIT

      rm -f "${filename}"

      FILETYPE="zip"
    fi
  fi

  # check for .img
  if [[ -z "${FILETYPE}" ]]; then
    if /usr/bin/file -b "${filename}" | grep -E -q "(DOS/MBR boot sector|GUID Partition Table)"; then
      echo -ne "img identified, validating, "

      # the file seems to be a full-fledged disk image (MBR or GPT) so lets
      # check if we have exactly 3 partitions
      if ! /usr/sbin/parted -sm "${filename}" print 2>/dev/null | tail -1 | grep -E -q "3:.*:ext4:"; then
        echo "ERROR: (parted)"
        exit 1
      fi

      # Determine if rootfs resize would be needed by comparing current rootfs partition
      # size with the rootfs partition size inside the new image.
      ROOTFS_DEV=$(/sbin/blkid --label rootfs 2>/dev/null || true)
      if [[ -n "${ROOTFS_DEV}" ]]; then
        ROOTFS_SIZE=$(/sbin/blockdev --getsize64 "${ROOTFS_DEV}" 2>/dev/null || true)
      else
        ROOTFS_SIZE=""
      fi

      if [[ -n "${ROOTFS_SIZE}" ]]; then
        # Determine rootfs partition size inside image using parted machine-readable output
        # parted -sm format: number:start:end:size:filesystem:name:flags
        ROOTFS_IMG_SIZE=$(/usr/sbin/parted -sm "${filename}" unit B print 2>/dev/null | \
          awk -F: '$1=="2" { gsub(/B$/,"",$4); print $4; exit }')

        # If resize is needed (image rootfs larger or smaller)
        if [[ -n "${ROOTFS_IMG_SIZE}" ]] && [[ "${ROOTFS_IMG_SIZE}" != "${ROOTFS_SIZE}" ]]; then

          # For enlarge: check whether the img file itself blocks the required userfs shrink.
          if [[ "${ROOTFS_IMG_SIZE}" -gt "${ROOTFS_SIZE}" ]]; then
            SHIFT_B=$(( ROOTFS_IMG_SIZE - ROOTFS_SIZE ))
            IMG_BYTES=$(stat -c%s "${filename}" 2>/dev/null || echo 0)
            USERFS_DEV_TMP=$(/sbin/blkid --label userfs 2>/dev/null || true)
            if [[ -n "${USERFS_DEV_TMP}" ]]; then
              USERFS_BYTES=$(/sbin/blockdev --getsize64 "${USERFS_DEV_TMP}" 2>/dev/null || echo 0)
              if [[ $((USERFS_BYTES - SHIFT_B)) -lt ${IMG_BYTES} ]]; then
                echo "ERROR: cannot enlarge rootfs — the uploaded img file (${IMG_BYTES} bytes) occupies"
                echo "ERROR: the userfs space needed to complete the resize. Free userfs space first.<br/>"
                exit 1
              fi
            fi
          fi

          sync 2>/dev/null || true
          echo -ne "resize rootfs, "
          if ! resize_rootfs "${ROOTFS_SIZE}" "${ROOTFS_IMG_SIZE}"; then
            echo "ERROR: (resize_rootfs)<br/>"
            exit 1
          fi
        fi
      fi
      mv -f "${filename}" "${TMPDIR}/new_firmware.img"

      FILETYPE="img"
    fi
  fi

  # check for ext4 rootfs filesystem
  if [[ -z "${FILETYPE}" ]]; then
    if /usr/bin/file -b "${filename}" | grep -E -q "ext4 filesystem.*rootfs"; then
      echo -ne "rootfs ext4 identified, validating, "

      # the file seems to be an ext4 fs of the rootfs lets check if the ext4 is valid
      if ! /sbin/e2fsck -nf "${filename}" 2>/dev/null >/dev/null; then
        echo "ERROR: (e2fsck)"
        exit 1
      fi

      mv -f "${filename}" "${TMPDIR}/rootfs.ext4"

      FILETYPE="ext4"
    fi
  fi

  # check for vfat bootfs filesystem
  if [[ -z "${FILETYPE}" ]]; then
    if /usr/bin/file -b "${filename}" | grep -E -q "DOS/MBR boot sector.*bootfs.*FAT"; then
      echo -ne "bootfs vfat identified, validating, "

      # the file seems to be a vfat fs of the bootfs lets check if the ext4 is valid
      #/sbin/fsck.fat -nf ${filename} 2>/dev/null >/dev/null
      #if [ $? -ne 0 ]; then
      #  echo "ERROR: (fsck.fat)"
      #  exit 1
      #fi

      mv -f "${filename}" "${TMPDIR}/bootfs.vfat"

      FILETYPE="vfat"
    fi
  fi

  if [[ -z "${FILETYPE}" ]]; then
    echo "ERROR: no valid filetype found"
    exit 1
  else
    echo "OK<br/>"
  fi

  ######
  # now we have unarchived everyting to TMPDIR, so lets check if it is valid
  echo -ne "[6/7] Verifying uploaded data..."

  # start a progress bar outputing dots every few seconds
  awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
  PROGRESS_PID=$!
  # shellcheck disable=SC2064
  trap "kill ${PROGRESS_PID}; on_exit" EXIT

  # check for sha256 checksums
  (cd "${TMPDIR}";
    for chk_file in *.sha256; do
      [[ -f "${chk_file}" ]] || break
      if ! /usr/bin/sha256sum -sc "${chk_file}"; then
        echo "ERROR: (sha256sum)"
        exit 1
      else
        echo -ne "OK (sha256sum), "
      fi
    done
  ) || exit 1

  # check for md5 checksums
  (cd "${TMPDIR}";
    for chk_file in *.md5; do
      [[ -f "${chk_file}" ]] || break
      if ! /usr/bin/md5sum -sc "${chk_file}"; then
        echo "ERROR: (md5sum)"
        exit 1
      else
        echo -ne "OK (md5sum), "
      fi
    done
  ) || exit 1

  # stop the progress output
  kill ${PROGRESS_PID} && trap "on_exit" EXIT

  echo "DONE<br>"

  ######
  # now we check if update_script is required and found and if so we
  # flag this firmware update accordingly
  echo -ne "[7/7] Preparing firmware update... "

  if ! ls "${TMPDIR}"/*.img >/dev/null 2>&1 &&
     ! ls "${TMPDIR}"/*.ext4 >/dev/null 2>&1 &&
     ! ls "${TMPDIR}"/*.vfat >/dev/null 2>&1; then
    if [[ ! -x "${TMPDIR}/update_script" ]]; then
      echo "ERROR: (update_script)"
      exit 1
    fi

    echo "update_script found, "
  fi

  rm -rf /usr/local/.firmwareUpdate
  if ! ln -sfn "${TMPDIR}" /usr/local/.firmwareUpdate; then
    echo "ERROR: (ln)"
    exit 1
  fi

  # prepared: from here on the extraction directory is the update, kept on a failure
  FWPREPARE_FILE=""
  echo "OK, DONE<br/>"
}

######
# function that is performing the unattended firmware update by
# checking if there is an /usr/local/.firmwareUpdate link to the
# directory containing the update files
fwinstall()
{
  echo -ne "[1/5] Validate update directory... "
  UPDATEDIR=$(readlink -f /usr/local/.firmwareUpdate)
  if [[ -z "${UPDATEDIR}" ]] || [[ ! -d "${UPDATEDIR}" ]]; then
    echo "ERROR: (updatedir)<br/>"
    exit 1
  fi
  echo "OK<br/>"

  # check for executable update_script in UPDATEDIR
  echo -ne "[2/5] Checking update_script... "
  if [[ -f "${UPDATEDIR}/update_script" ]]; then
    if [[ ! -x "${UPDATEDIR}/update_script" ]]; then
      echo "ERROR: update_script NOT executable<br/>"
      exit 1
    fi
    echo "exists, executing:<br/>"
    echo "================================================<br/>"

    # execute update_script
    if ! (cd "${UPDATEDIR}" && "${UPDATEDIR}/update_script" HM-RASPBERRYMATIC); then
      echo "<br/>================================================<br/>"
      echo "ERROR: update_script failed!<br/>"
      exit 1
    fi
    echo "<br/>================================================<br/>"

    # update script succeeded, lets finish immediately
    echo "DONE (succeeded)<br/>"
    return 0
  else
    echo "no 'update_script', OK<br/>"
  fi

  # check if there is an ext4 file waiting for us in UPDATEDIR
  echo -ne "[3/5] Checking for rootfs filesystem images... "
  FLASHED_ROOTFS=0
  for ext4_file in "${UPDATEDIR}"/*.ext4; do
    [[ -f ${ext4_file} ]] || break

    # lets see if this is rootfs
    if file -b "${ext4_file}" | grep -E -q "ext4 filesystem.*rootfs"; then
      echo -ne "found ($(basename "${ext4_file}")), "

      # find out the rootfs device node
      ROOTFS_DEV=$(/sbin/blkid --label rootfs)
      if [[ -z "${ROOTFS_DEV}" ]]; then
        echo "ERROR: (blkid)<br/>"
        exit 1
      fi

      # get rootfs partition size in bytes
      ROOTFS_SIZE=$(/sbin/blockdev --getsize64 "${ROOTFS_DEV}")
      if [[ -z "${ROOTFS_SIZE}" ]]; then
        echo "ERROR: (blockdev rootfs)<br/>"
        exit 1
      fi

      # check if the found rootfs ext4 file matches the current rootfs partition size
      if [[ "${ROOTFS_SIZE}" != $(stat -c%s "${ext4_file}") ]]; then
        ROOTFS_IMG_SIZE=$(stat -c%s "${ext4_file}")
        sync 2>/dev/null || true
        echo -ne "resize rootfs, "
        if ! resize_rootfs "${ROOTFS_SIZE}" "${ROOTFS_IMG_SIZE}"; then
          echo "ERROR: (resize_rootfs)<br/>"
          exit 1
        fi

        ROOTFS_DEV=$(/sbin/blkid --label rootfs)
        if [[ -z "${ROOTFS_DEV}" ]]; then
          echo "ERROR: (blkid)<br/>"
          exit 1
        fi
      fi

      # find out if the hardware platform of the current rootfs and the one
      # we are going to flash are the same
      ROOTFS_PLATFORM=$(grep PLATFORM= /VERSION | cut -d= -f2)
      if [[ -z "${ROOTFS_PLATFORM}" ]]; then
        echo "ERROR: (ROOTFS_PLATFORM)<br/>"
        exit 1
      fi

      # mount fs readonly
      if ! mount -o ro,loop "${ext4_file}" /mnt; then
        echo "ERROR: (lo mount)<br/>"
        exit 1
      fi

      # get platform info in image file
      IMG_PLATFORM=$(grep PLATFORM= /mnt/VERSION | cut -d= -f2)

      # unmount immediately
      if ! umount -f /mnt; then
        echo "ERROR: (umount /mnt)<br/>"
        exit 1
      fi

      # check if plaform is non-empty
      if [[ -z "${IMG_PLATFORM}" ]]; then
        echo "ERROR: (IMG_PLATFORM)<br/>"
        exit 1
      fi

      # check if both PLATFORM match
      if [[ "${ROOTFS_PLATFORM}" != "${IMG_PLATFORM}" ]]; then
        echo "ERROR: incorrect hardware platform (${IMG_PLATFORM} != ${ROOTFS_PLATFORM})<br/>"
        exit 1
      fi

      # unmount /rootfs and flash the image using dd
      echo -ne "flashing.."
      umount -f "${ROOTFS_DEV}"

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # use dd to write the image file to the boot partition
      if ! /bin/dd if="${ext4_file}" of="${ROOTFS_DEV}" bs=4M conv=fsync status=none; then
        echo "ERROR: (dd)<br/>"
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} && trap "on_exit" EXIT

      if ! mount -o ro "${ROOTFS_DEV}" /rootfs; then
        echo "ERROR: (mount)<br/>"
        exit 1
      fi

      echo "OK<br/>"

      FLASHED_ROOTFS=1
      break
    fi

  done
  if [[ ${FLASHED_ROOTFS} -eq 0 ]]; then
    echo "none found, OK<br/>"
  fi

  # check if there is an vfat file waiting for us in UPDATEDIR
  echo -ne "[4/5] Checking for bootfs filesystem images... "
  FLASHED_BOOTFS=0
  for vfat_file in "${UPDATEDIR}"/*.vfat; do
    [[ -f ${vfat_file} ]] || break

    # lets see if this is bootfs
    if file -b "${vfat_file}" | grep -E -q "DOS/MBR boot sector.*mkfs.fat.*bootfs.*FAT"; then
      echo -ne "found ($(basename "${vfat_file}")), "

      # find out the bootfs device node
      BOOTFS_DEV=$(/sbin/blkid --label bootfs)
      if [[ -z "${BOOTFS_DEV}" ]]; then
        echo "ERROR: (blkid)<br/>"
        exit 1
      fi

      # get bootfs partition size in bytes
      BOOTFS_SIZE=$(/sbin/blockdev --getsize64 "${BOOTFS_DEV}")
      if [[ -z "${BOOTFS_SIZE}" ]]; then
        echo "ERROR: (blockdev bootfs)<br/>"
        exit 1
      fi

      # check if the found bootfs vfat file matches the current bootfs partition size
      if [[ "${BOOTFS_SIZE}" != $(stat -c%s "${vfat_file}") ]]; then
        echo "ERROR: bootfs partition has different size than provided image<br/>"
        exit 1
      fi

      # find out if the hardware platform of the current rootfs and the one
      # we are going to flash are the same
      BOOTFS_PLATFORM=$(grep PLATFORM= /VERSION | cut -d= -f2)
      if [[ -z "${BOOTFS_PLATFORM}" ]]; then
        echo "ERROR: (BOOTFS_PLATFORM)<br/>"
        exit 1
      fi

      # mount fs readonly
      if ! mount -o ro,loop "${vfat_file}" /mnt; then
        echo "ERROR: (lo mount)<br/>"
        exit 1
      fi

      # get platform info in image file
      IMG_PLATFORM=$(grep PLATFORM= /mnt/VERSION | cut -d= -f2)

      # unmount immediately
      if ! umount -f /mnt; then
        echo "ERROR: (umount /mnt)<br/>"
        exit 1
      fi

      # check if plaform is non-empty
      if [[ -z "${IMG_PLATFORM}" ]]; then
        echo "ERROR: (IMG_PLATFORM)<br/>"
        exit 1
      fi

      # check if both PLATFORM match
      if [[ "${BOOTFS_PLATFORM}" != "${IMG_PLATFORM}" ]]; then
        echo "ERROR: incorrect hardware platform (${IMG_PLATFORM} != ${BOOTFS_PLATFORM})<br/>"
        exit 1
      fi

      # backup the user files on the bootfs before overwriting it
      backup_bootfs_files

      # unmount /bootfs and flash the image using dd
      echo -ne "flashing.."
      umount -f "${BOOTFS_DEV}"

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # use dd to write the image file to the boot partition
      if ! /bin/dd if="${vfat_file}" of="${BOOTFS_DEV}" bs=4M conv=fsync status=none; then
        echo "ERROR: (dd)<br/>"
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} && trap "on_exit" EXIT

      if ! mount -o ro "${BOOTFS_DEV}" /bootfs; then
        echo "ERROR: (mount)<br/>"
        exit 1
      fi

      # restore the user files after the bootfs overwrite
      restore_bootfs_files

      echo "OK<br/>"

      FLASHED_BOOTFS=1
      break
    fi
  done
  if [[ ${FLASHED_BOOTFS} -eq 0 ]]; then
    echo "none found, OK<br/>"
  fi

  ######
  # check for a full-fledged image in update dir
  echo -ne "[5/5] Checking for image file... "

  # if we flashed either rootfs or bootfs we are finished
  if [[ ${FLASHED_ROOTFS} -eq 1 ]] || [[ ${FLASHED_BOOTFS} -eq 1 ]]; then
    echo "skipped, OK<br/>"
    return 0
  fi

  FLASHED_IMG=0
  for img_file in "${UPDATEDIR}"/*.img; do
    [[ -f ${img_file} ]] || break

    echo -ne "found, "

    # find out which will be the next lofs device node
    LOFS_DEV=$(/sbin/losetup -f)

    # perform a lofs mount of the image file
    if ! /sbin/losetup -r -f "${img_file}"; then
      echo "ERROR: (losetup)<br/>"
      exit 1
    fi

    # lets scan for partitions using partprobe
    if ! /usr/sbin/partprobe "${LOFS_DEV}"; then
      echo "ERROR: (partprobe)<br/>"
      exit 1
    fi

    # find out the bootfs loop device node
    BOOTFS_LOOPDEV=$(/sbin/blkid | grep -E "${LOFS_DEV}.*bootfs" | cut -f1 -d:)
    if [[ -n "${BOOTFS_LOOPDEV}" ]]; then
      # found out the bootfs main device
      BOOTFS_DEV=$(/sbin/blkid | grep -v "${LOFS_DEV}" | grep bootfs | cut -f1 -d:)
      if [[ -z "${BOOTFS_DEV}" ]]; then
        echo "ERROR: (blkid bootfs)<br/>"
        exit 1
      fi

      # get boot partition size in bytes
      BOOTFS_SIZE=$(/sbin/blockdev --getsize64 "${BOOTFS_DEV}")
      if [[ -z "${BOOTFS_SIZE}" ]]; then
        echo "ERROR: (blockdev bootfs)<br/>"
        exit 1
      fi

      # get boot lofs partition size in bytes
      BOOTFS_LOOPSIZE=$(/sbin/blockdev --getsize64 "${BOOTFS_LOOPDEV}")
      if [[ -z "${BOOTFS_LOOPSIZE}" ]]; then
        echo "ERROR: (blockdev bootfs loopfs)<br/>"
        exit 1
      fi

      # check if the found bootfs loopfs size matches the current bootfs partition size
      if [[ "${BOOTFS_SIZE}" != "${BOOTFS_LOOPSIZE}" ]]; then
        echo "ERROR: bootfs partition has different size than provided image<br/>"
        exit 1
      fi

      # find out if the hardware platform of the current rootfs and the one
      # we are going to flash are the same
      BOOTFS_PLATFORM=$(grep PLATFORM= /VERSION | cut -d= -f2)
      if [[ -z "${BOOTFS_PLATFORM}" ]]; then
        echo "ERROR: (BOOTFS_PLATFORM)<br/>"
        exit 1
      fi

      # mount fs readonly
      if ! mount -o ro,loop "${BOOTFS_LOOPDEV}" /mnt; then
        echo "ERROR: (lo mount)<br/>"
        exit 1
      fi

      # get platform info in image file
      IMG_PLATFORM=$(grep PLATFORM= /mnt/VERSION | cut -d= -f2)

      # unmount immediately
      if ! umount -f /mnt; then
        echo "ERROR: (umount /mnt)<br/>"
        exit 1
      fi

      # check if plaform is non-empty
      if [[ -z "${IMG_PLATFORM}" ]]; then
        echo "ERROR: (IMG_PLATFORM)<br/>"
        exit 1
      fi

      # check if both PLATFORM match
      if [[ "${BOOTFS_PLATFORM}" != "${IMG_PLATFORM}" ]]; then
        echo "ERROR: incorrect hardware platform (${IMG_PLATFORM} != ${BOOTFS_PLATFORM})<br/>"
        exit 1
      fi

      # backup the user files on the bootfs before overwriting it
      backup_bootfs_files

      # unmount /bootfs and flash the image using dd
      echo -ne "flashing bootfs.."
      umount -f "${BOOTFS_DEV}"

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # use dd to write the image file to the boot partition
      if ! /bin/dd if="${BOOTFS_LOOPDEV}" of="${BOOTFS_DEV}" bs=4M conv=fsync status=none; then
        echo "ERROR: (dd)<br/>"
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} && trap "on_exit" EXIT

      if ! mount -o ro "${BOOTFS_DEV}" /bootfs; then
        echo "ERROR: (mount)<br/>"
        exit 1
      fi

      # restore the user files after the bootfs overwrite
      restore_bootfs_files

      echo -ne "OK, "

      # on platforms with dedicated pc-bios (non UEFI) boot loaders
      # we have to update them as well.
      if [[ "${BOOTFS_PLATFORM}" == "ova" ]] ||
         [[ "${BOOTFS_PLATFORM}" == "odroid-c4" ]] ||
         [[ "${BOOTFS_PLATFORM}" == "odroid-n2" ]] ||
         [[ "${BOOTFS_PLATFORM}" == "odroid-c2" ]]; then
        BOOTFS_ROOTDEV="/dev/$(basename "$(dirname "$(readlink "/sys/class/block/${BOOTFS_DEV#/dev/}")")")"
        BOOTFS_START=$(/sbin/fdisk -l "${BOOTFS_ROOTDEV}" | grep FAT32 | head -1 | awk '{ printf $3 }')
        BOOTFS_LOOPROOTDEV=${LOFS_DEV}
        BOOTFS_LOOPSTART=$(/sbin/fdisk -l "${BOOTFS_LOOPROOTDEV}" | grep FAT32 | head -1 | awk '{ printf $3 }')
        echo -ne "updating bootloader "
        if [[ "${BOOTFS_START}" == "${BOOTFS_LOOPSTART}" ]] && [[ "${BOOTFS_LOOPSTART}" -ge 2048 ]]; then
          if [[ "${BOOTFS_PLATFORM}" == "odroid-c4" ]] ||
             [[ "${BOOTFS_PLATFORM}" == "odroid-n2" ]] ||
             [[ "${BOOTFS_PLATFORM}" == "odroid-c2" ]]; then
            # ODroid-C4/N2/C2 has U-Boot in seperate boot sector
            echo -ne "(U-Boot)... "
            /bin/dd if="${BOOTFS_LOOPROOTDEV}" of="${BOOTFS_ROOTDEV}" bs=512 count=10239 seek=1 skip=1 conv=fsync status=none
            result=$?
          else
            # x86 with GRUB
            echo -ne "(GRUB)... "
            /bin/dd if="${BOOTFS_LOOPROOTDEV}" of="${BOOTFS_ROOTDEV}" bs=512 count=2047 seek=1 skip=1 conv=fsync status=none
            result=$?
          fi

          if [[ ${result} -ne 0 ]]; then
            echo "ERROR: (dd)<br/>"
            exit 1
          fi
          echo -ne "OK, "
        else
          echo -ne "WARNING: (${BOOTFS_START}:${BOOTFS_LOOPSTART}), "
        fi
      fi
    fi

    # find out the rootfs loop device node
    ROOTFS_LOOPDEV=$(/sbin/blkid | grep -E "${LOFS_DEV}.*rootfs" | cut -f1 -d:)
    if [[ -n "${ROOTFS_LOOPDEV}" ]]; then
      # found out the rootfs main device
      ROOTFS_DEV=$(/sbin/blkid | grep -v "${LOFS_DEV}" | grep rootfs | cut -f1 -d:)
      if [[ -z "${ROOTFS_DEV}" ]]; then
        echo "ERROR: (blkid rootfs)<br/>"
        exit 1
      fi

      # get root partition size in bytes
      ROOTFS_SIZE=$(/sbin/blockdev --getsize64 "${ROOTFS_DEV}")
      if [[ -z "${ROOTFS_SIZE}" ]]; then
        echo "ERROR: (blockdev rootfs)<br/>"
        exit 1
      fi

      # get root lofs partition size in bytes
      ROOTFS_LOOPSIZE=$(/sbin/blockdev --getsize64 "${ROOTFS_LOOPDEV}")
      if [[ -z "${ROOTFS_LOOPSIZE}" ]]; then
        echo "ERROR: (blockdev rootfs loopfs)<br/>"
        exit 1
      fi

      # check if the found rootfs loopfs size matches the current rootfs partition size
      if [[ "${ROOTFS_SIZE}" != "${ROOTFS_LOOPSIZE}" ]]; then
        echo "ERROR: rootfs partition has different size than provided image<br/>"
        exit 1
      fi

      # find out if the hardware platform of the current rootfs and the one
      # we are going to flash are the same
      ROOTFS_PLATFORM=$(grep PLATFORM= /VERSION | cut -d= -f2)
      if [[ -z "${ROOTFS_PLATFORM}" ]]; then
        echo "ERROR: (ROOTFS_PLATFORM)<br/>"
        exit 1
      fi

      # mount fs readonly
      if ! mount -o ro,loop "${ROOTFS_LOOPDEV}" /mnt; then
        echo "ERROR: (lo mount)<br/>"
        exit 1
      fi

      # get platform info in image file
      IMG_PLATFORM=$(grep PLATFORM= /mnt/VERSION | cut -d= -f2)

      # unmount immediately
      if ! umount -f /mnt; then
        echo "ERROR: (umount /mnt)<br/>"
        exit 1
      fi

      # check if plaform is non-empty
      if [[ -z "${IMG_PLATFORM}" ]]; then
        echo "ERROR: (IMG_PLATFORM)<br/>"
        exit 1
      fi

      # check if both PLATFORM match
      if [[ "${ROOTFS_PLATFORM}" != "${IMG_PLATFORM}" ]]; then
        echo "ERROR: incorrect hardware platform (${IMG_PLATFORM} != ${ROOTFS_PLATFORM})<br/>"
        exit 1
      fi

      # unmount /rootfs and flash the image using dd
      echo -ne "flashing rootfs.."
      umount -f "${ROOTFS_DEV}"

      # start a progress bar outputing dots every few seconds
      awk 'BEGIN{while(1){printf".";fflush();system("sleep 3");}}' &
      PROGRESS_PID=$!
      # shellcheck disable=SC2064
      trap "kill ${PROGRESS_PID}; on_exit" EXIT

      # use dd to write the image file to the boot partition
      if ! /bin/dd if="${ROOTFS_LOOPDEV}" of="${ROOTFS_DEV}" bs=4M conv=fsync status=none; then
        echo "ERROR: (dd)<br/>"
        exit 1
      fi

      # stop the progress output
      kill ${PROGRESS_PID} && trap "on_exit" EXIT

      if ! mount -o ro "${ROOTFS_DEV}" /rootfs; then
        echo "ERROR: (mount)<br/>"
        exit 1
      fi

      echo -ne "OK, "

    fi

    # detach all lofs devices
    if ! /sbin/losetup -d "${LOFS_DEV}"; then
      echo "ERROR: (lofs detach)<br/>"
      exit 1
    fi

    echo "DONE<br/>"

    FLASHED_IMG=1
    break
  done
  if [[ ${FLASHED_IMG} -eq 0 ]]; then
    echo "none found, OK<br/>"
  else
    return 0
  fi

  echo "<br/>"
  echo "WARNING: no firmware update/recovery performed<br/>"
  exit 1
}

#################################
# main body starts here

# there can be only one! (atomically claim the recovery action lock
# shared with the CGI scripts of the recovery system). If the caller
# (firmware_update.cgi) already holds the lock it sets RECOVERY_LOCK_HELD=1
# and also remains responsible for releasing it.
. /lib/librecovery.sh
RECOVERY_LOCK_OWNER=0
# only record signals until the EXIT trap that releases the lock is in place
recovery_defer_signals
if [[ "${RECOVERY_LOCK_HELD}" == "1" ]] && recovery_locked; then
  :
elif recovery_lock; then
  RECOVERY_LOCK_OWNER=1
else
  echo "ERROR: Firmware Update or another recovery action already running<br/>"
  exit 1
fi

# capture on EXIT and create the marker file (used by index.cgi to
# display the update progress)
trap 'on_exit' EXIT
recovery_trap_signals
touch /tmp/.runningFirmwareUpdate

# source all data from /var/hm_mode
[[ -r /var/hm_mode ]] && . /var/hm_mode

# fast blink magenta on RPI-RF-MOD or HB-RF-USB/HB-RF-USB-2
if [[ "${HM_RTC}" == "rx8130" ]] || lsusb | grep -q 0403:6f70 || lsusb | grep -q 10c4:8c07; then
  if { [[ -e /sys/class/leds/rpi_rf_mod:rgb:status/multi_index ]] || [[ -e /sys/class/leds/rpi_rf_mod:green/trigger ]]; }; then
    /bin/hss_ledctl --led rpi-rf-mod system magenta fast
  fi
fi

# if an argument was given (filename of the update file/data)
# we run fwprepare to verify its validity
if [[ "$#" -eq 1 ]] && [[ -n "${1}" ]]; then
  echo "Preparing firmware update:<br/>"
  fwprepare "${1}"
  echo "Finished preparation successfully.<br/><br/>"
fi

# run the fwinstall function to actually
# run the unattended firmware update
echo "Starting firmware update (DO NOT INTERRUPT!!!):<br/>"
fwinstall
echo "Finished firmware update successfully.<br/>"

exit 0
