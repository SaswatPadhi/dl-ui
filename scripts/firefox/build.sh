#!/bin/sh
# Builds what gives curl, and curl_cffi in Python, all of Firefox's ways (firefox.c; dlui/look.py
# says why): for the image, for CI, and to run dl-ui without one.
#
#   build.sh PYTHON PREFIX [DESTDIR]
#
# installs PREFIX/lib/firefox.so and PREFIX/bin/curl-firefox: the system's curl on the libcurl of
# PYTHON's curl_cffi (dl-ui's environment's: .venv/bin/python .venv, say). Needs a C compiler.
set -eu

python=$1
case $2 in /*) prefix=$2 ;; *) prefix=$PWD/$2 ;; esac
out=${3:-}$prefix
here=$(cd "$(dirname "$0")" && pwd)

# Where that libcurl is, and the Python it's made for, whose names it needs; and whom it's to pose as
eval "$("$python" - <<'END'
import sys, sysconfig
from importlib.util import find_spec
from pathlib import Path
from shlex import quote

from dlui import look

library = sysconfig.get_config_var("INSTSONAME")
folders = [sysconfig.get_config_var("LIBDIR"), Path(sys.base_prefix, "lib")]
shared = next(p for f in folders if (p := Path(f, library)).is_file())
libcurl = next(Path(find_spec("curl_cffi").origin).parent.glob("_wrapper*.so"))
print(f"preloads={quote(f'{shared} {libcurl}')} target={look.TARGET} curves={look.CURVES}")
END
)"

mkdir -p "$out/lib" "$out/bin"
${CC:-cc} -O2 -Wall -shared -fPIC -o "$out/lib/firefox.so" "$here/firefox.c"
cat > "$out/bin/curl-firefox" <<END
#!/bin/sh
# curl, as Firefox to a site: on curl_cffi's libcurl (dl-ui's scripts/firefox)
export LD_PRELOAD="$prefix/lib/firefox.so $preloads"
export CURL_IMPERSONATE=\${CURL_FIREFOX_TARGET:-$target} CURL_IMPERSONATE_HEADERS=no
export CURL_FIREFOX_CURVES=\${CURL_FIREFOX_CURVES:-$curves}
unset CURL_FIREFOX_AGENT # (a tool's: curl is given all that it's to say)
exec curl "\$@"
END
chmod 755 "$out/bin/curl-firefox"
[ "$out" != "$prefix" ] || "$prefix/bin/curl-firefox" --version
