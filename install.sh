#!/bin/bash
# Installs Lumina for the current user. Run it again after changing the code,
# or to change the options.
#
#   ./install.sh                   keep your current choices
#   ./install.sh --computer        let her read files and run approved commands
#   ./install.sh --no-computer     conversation only (the default)
#   ./install.sh --threshold 0.4   clap sensitivity (lower is more sensitive)
#   ./install.sh --sensitivity 5   how easily talking interrupts her (default 4)
#   ./install.sh --remove          uninstall Lumina (keeps OpenJarvis)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/src"
APP="$HOME/.local/share/lumina"
BIN="$HOME/.local/bin"
UNITS="$HOME/.config/systemd/user"
MENU="$HOME/.local/share/applications/lumina.desktop"
ICON="$HOME/.local/share/icons/hicolor/scalable/apps/lumina.svg"
VENV="$HOME/.openjarvis/.venv/bin"

computer="" threshold="" sensitivity="" remove=0
while [ $# -gt 0 ]; do
    case "$1" in
        --computer) computer=yes ;;
        --no-computer) computer=no ;;
        --threshold)
            threshold="${2:-}"; shift
            [[ "$threshold" =~ ^[0-9]*\.?[0-9]+$ ]] || { echo "--threshold needs a number, such as 0.25"; exit 2; } ;;
        --sensitivity)
            sensitivity="${2:-}"; shift
            [[ "$sensitivity" =~ ^[0-9]*\.?[0-9]+$ ]] || { echo "--sensitivity needs a number, such as 4"; exit 2; } ;;
        --remove) remove=1 ;;
        *) echo "Unknown option: $1"; exit 2 ;;
    esac
    shift
done

if [ "$(id -u)" -eq 0 ] && [ -z "${LUMINA_TEST:-}" ]; then
    echo "Run this without sudo."; exit 1
fi

stop_service() {  # name
    if [ -f "$UNITS/$1.service" ]; then
        systemctl --user disable --now "$1" >/dev/null 2>&1 || true
        rm -f "$UNITS/$1.service"
    fi
}

close_open_windows() {
    pkill -f '^[^ ]*python[0-9.]* [^ ]*(lumina_orb|lumina_voice|lumina_clap)\.py' 2>/dev/null || true
}

if [ "$remove" = 1 ]; then
    close_open_windows
    stop_service lumina-clap
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    rm -f "$BIN/lumina" "$MENU" "$ICON"
    for file in lumina_orb.py lumina_voice.py lumina_clap.py lumina_pdf.py options voice-options; do rm -f "$APP/$file"; done
    rmdir "$APP" 2>/dev/null || true
    echo "Lumina is removed. OpenJarvis and her memories are still there."
    exit 0
fi

[ -x "$VENV/python" ] || { echo "OpenJarvis isn't installed in ~/.openjarvis."; exit 1; }

# Keep the choices from the version that's installed now.
unit="$UNITS/lumina-clap.service"
if [ -f "$unit" ]; then
    line="$(grep '^ExecStart=' "$unit" || true)"
    [ -n "$computer" ] || { [[ "$line" == *--computer* ]] && computer=yes || computer=no; }
    [ -n "$threshold" ] || { [[ "$line" =~ --threshold\ ([0-9.]+) ]] && threshold="${BASH_REMATCH[1]}"; } || true
fi
if [ -z "$sensitivity" ] && [[ "$(cat "$APP/voice-options" 2>/dev/null)" =~ --sensitivity\ ([0-9.]+) ]]; then
    sensitivity="${BASH_REMATCH[1]}"
fi
computer="${computer:-no}" threshold="${threshold:-0.25}" sensitivity="${sensitivity:-4}"

if ! /usr/bin/python3 -c "import cairo, gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk" 2>/dev/null \
    || ! command -v parec >/dev/null; then
    echo "Installing the window and sound tools she needs (asks for your password)..."
    sudo apt-get install -y python3-gi python3-gi-cairo gir1.2-gtk-3.0 pulseaudio-utils
fi

close_open_windows
mkdir -p "$APP" "$BIN" "$(dirname "$MENU")" "$(dirname "$ICON")"
cp "$SRC"/lumina_orb.py "$SRC"/lumina_voice.py "$SRC"/lumina_clap.py "$SRC"/lumina_pdf.py "$APP/"
cp "$SRC/lumina" "$BIN/lumina"
cp "$SRC/lumina.svg" "$ICON"

chmod +x "$BIN/lumina"
if [ "$computer" = yes ]; then echo "--computer" > "$APP/options"; else : > "$APP/options"; fi
echo "--sensitivity $sensitivity" > "$APP/voice-options"
cat > "$MENU" <<END
[Desktop Entry]
Type=Application
Name=Lumina
Comment=Talk to your assistant
Exec=$BIN/lumina --listen
Icon=lumina
Terminal=false
Categories=Utility;
StartupWMClass=lumina
END
gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
update-desktop-database -q "$(dirname "$MENU")" 2>/dev/null || true

# Her name, unless you've already given her instructions that use it.
if ! grep -q '^default_system_prompt.*Lumina' "$HOME/.openjarvis/config.toml" 2>/dev/null; then
    "$VENV/jarvis" config set agent.default_system_prompt "You are Lumina, a helpful AI assistant running on the user's own laptop. Your name is Lumina. You are talking out loud, so keep answers short and use plain sentences without formatting." >/dev/null 2>&1
fi

extra=(); [ "$computer" = yes ] && extra=(--computer)
"$VENV/python" "$APP/lumina_clap.py" --install --threshold "$threshold" "${extra[@]}"

echo
echo "Lumina is ready. Clap twice, open her from your apps, or type: lumina"
[ "$computer" = yes ] && echo "Computer access: on (she asks before each command)" || echo "Computer access: off"
echo "Clap sensitivity: $threshold"
echo "Interrupt sensitivity: $sensitivity (higher is easier)"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Open a new terminal before typing lumina." ;; esac
