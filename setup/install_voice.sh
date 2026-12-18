#!/bin/sh
set -eu
# Run in the DSH-go Ubuntu environment. Creates the isolated PILK runtime and
# downloads/verifies the pinned local SenseVoice assets.
server_dir="${1:-$(dirname "$0")/../server}"
data_dir="${WECHAT_DATA_DIR:-${DSH_HOME:-$HOME/.dsh}/wechat-mcp}"
mkdir -p "$data_dir"
python3 -m venv "$data_dir/voice-venv"
CC=gcc "$data_dir/voice-venv/bin/pip" install --no-cache-dir pilk==0.2.4
python3 "$server_dir/prepare_voice_model.py"
echo "voice runtime ready at $data_dir/voice-venv"
