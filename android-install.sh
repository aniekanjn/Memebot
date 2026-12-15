#!/data/data/com.termux/files/usr/bin/bash
# One-time Android setup inside Termux. Run with: bash ~/memebot/android-install.sh
set -e
cd "$(dirname "$0")"

echo "Setting up the meme coin bot on your phone. This takes a few minutes..."
yes | pkg update -y >/dev/null 2>&1 || true
pkg install -y python nano

# Shortcut: typing "memebot" in Termux opens the menu from now on.
cat > "$PREFIX/bin/memebot" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
bash "$PWD/start.command"
EOF
chmod +x "$PREFIX/bin/memebot" start.command

echo
echo "Done. From now on, open Termux and type:  memebot"
echo
bash start.command
