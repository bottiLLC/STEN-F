#!/usr/bin/env bash
cd "$(dirname "$0")"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "==================================================="
echo "  STEN-F Launcher (Mac/Linux)"
echo "==================================================="
echo ""

# 1. Detect or bootstrap 'uv' (avoids PEP 668 pip errors on Homebrew / Ubuntu 24.04+)
if ! command -v uv &> /dev/null; then
    echo "[INFO] 'uv' package manager not found. Installing standalone uv..."
    if command -v curl &> /dev/null; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v wget &> /dev/null; then
        wget -qO- https://astral.sh/uv/install.sh | sh
    else
        echo "[ERROR] Neither 'uv' nor 'curl'/'wget' is available. Please install uv first."
        read -p "Press [Enter] key to exit..."
        exit 1
    fi
    if [ $? -ne 0 ]; then
        echo "[ERROR] Failed to install 'uv'."
        read -p "Press [Enter] key to exit..."
        exit 1
    fi
    export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
    if ! command -v uv &> /dev/null; then
        echo "[ERROR] 'uv' was installed but could not be found in PATH."
        read -p "Press [Enter] key to exit..."
        exit 1
    fi
    echo "[INFO] 'uv' installed successfully."
fi

# 2. Auto-detect Python entry point
ENTRY_POINT=""
for file in app.py main.py src/app.py; do
    if [ -f "$file" ]; then
        ENTRY_POINT="$file"
        break
    fi
done

if [ -z "$ENTRY_POINT" ]; then
    echo "[ERROR] Python entry point (app.py / main.py / src/app.py) not found."
    read -p "Press [Enter] key to exit..."
    exit 1
fi

# 3. Sync package dependencies (uv manages .venv and Python version automatically)
if [ -f "pyproject.toml" ]; then
    echo "[INFO] Syncing dependencies..."
    uv sync
    if [ $? -ne 0 ]; then
        echo "[ERROR] Failed to sync dependencies."
        read -p "Press [Enter] key to exit..."
        exit 1
    fi
fi

# 4. Launch Application
echo ""
echo "[INFO] Launching $ENTRY_POINT with Streamlit ..."
echo ""

uv run streamlit run "$ENTRY_POINT" --server.headless false

if [ $? -ne 0 ]; then
    echo ""
    echo "[WARNING] Application stopped or encountered an error."
fi

echo ""
read -p "Press [Enter] key to exit..."
