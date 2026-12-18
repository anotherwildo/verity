#!/bin/sh
# Print the `devices:` lines for compose.yaml: every optical drive's /dev/srN and the
# matching /dev/sgN (the SCSI generic device MakeMKV needs).
found=0
for sg in /sys/class/scsi_generic/sg*; do
    [ -d "$sg/device/block" ] || continue
    for blk in "$sg"/device/block/sr*; do
        [ -e "$blk" ] || continue
        sr="$(basename "$blk")"; g="$(basename "$sg")"
        model="$(cat "$sg/device/vendor" 2>/dev/null | xargs) $(cat "$sg/device/model" 2>/dev/null | xargs)"
        echo "      # $model"
        echo "      - /dev/$sr:/dev/$sr"
        echo "      - /dev/$g:/dev/$g"
        found=1
    done
done
[ "$found" = 1 ] || echo "No optical drives found." >&2
