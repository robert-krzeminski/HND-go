#!/bin/sh
# Build distributable binaries into release/.
#
#   ./release.sh                        all five targets
#   ./release.sh linux-arm64            just this one
#   ./release.sh --darwin-arm64 --windows-amd64
#   ./release.sh --list                 show the target names
#   VERSION=1.0 ./release.sh ...        pin the version (default: today)
#
# Only go is required: ui/dist is embedded, so no node and no cgo.
set -eu
cd "$(dirname "$0")"

TARGETS="linux-arm64 linux-amd64 windows-amd64 darwin-arm64 darwin-amd64"
VERSION=${VERSION:-$(date +%Y%m%d)}
src=src

list_targets() {
	printf '%s\n' $TARGETS
}

want=""
for arg in "$@"; do
	case "$arg" in
	--list | -l)
		list_targets
		exit 0
		;;
	--all)
		want="$want $(list_targets)"
		;;
	-*)
		want="$want ${arg#--}"
		;;
	*)
		want="$want $arg"
		;;
	esac
done
[ -n "$want" ] || want=$(list_targets)

# normalise linux/arm64 -> linux-arm64 and reject anything unknown
selected=""
for t in $want; do
	t=$(printf '%s' "$t" | tr '/' '-')
	case " $(list_targets | tr '\n' ' ') " in
	*" $t "*)
		selected="$selected $t"
		;;
	*)
		echo "unknown target '$t'" >&2
		echo "valid targets:" >&2
		list_targets | sed 's/^/  /' >&2
		exit 2
		;;
	esac
done

./src/ui/build.sh
mkdir -p release

build() {
	t=$1
	os=${t%%-*}
	arch=${t#*-}
	ext=""
	[ "$os" = windows ] && ext=".exe"
	name="hndcam-$VERSION-$t$ext"
	echo "building $name"
	CGO_ENABLED=0 GOOS=$os GOARCH=$arch \
		go build -C "$src" -trimpath -ldflags "-s -w" -o "../release/$name" .
	chmod 755 "release/$name"
}

for t in $selected; do
	os=${t%%-*}
	ext=""
	[ "$os" = windows ] && ext=".exe"
	rm -f "release/hndcam-$VERSION-$t$ext"
	build "$t"
done

if command -v sha256sum >/dev/null 2>&1; then
	(cd release && sha256sum hndcam-"$VERSION"-* >SHA256SUMS)
fi

echo
ls -l release
