#!/bin/zsh
cd "$(dirname "$0")"
echo "Starting Agent Quota Dashboard... open http://127.0.0.1:8765 in your browser"
python3 server.py
