#!/usr/bin/env python3
"""
JARVIS Quick Start Script

Usage:
    python run.py              # Start the server
    python run.py --dev        # Start with hot reload
    python run.py --check      # Check if everything is ready
"""

import sys
import os

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'src'))

# The same floor pyproject.toml declares: `pip install` refuses anything older.
MIN_PYTHON = (3, 12)


def check_python_version(version_info=None):
    """The Python floor is a requirement, not advice: the launcher refuses
    to start on anything older."""
    v = version_info or sys.version_info
    if v >= MIN_PYTHON:
        print(f"Python: {v[0]}.{v[1]}.{v[2]} ✓")
        return True
    print(f"Python: {v[0]}.{v[1]} (3.12+ required)")
    return False


def check_requirements():
    """Check if all requirements are installed."""
    missing = []
    
    try:
        import fastapi
    except ImportError:
        missing.append("fastapi")
    
    try:
        import uvicorn
    except ImportError:
        missing.append("uvicorn")
    
    try:
        import pydantic
    except ImportError:
        missing.append("pydantic")
    
    try:
        import httpx
    except ImportError:
        missing.append("httpx")
    
    if missing:
        print(f"Missing packages: {', '.join(missing)}")
        print("\nInstall from the lock files, exactly as CI does:")
        print("  pip install --require-hashes -r requirements-dev.lock")
        print("  pip install --no-deps -e .")
        return False
    
    return True


def check_ollama():
    """Check if Ollama is running."""
    try:
        import httpx
        response = httpx.get("http://localhost:11434/api/tags", timeout=5)
        if response.status_code == 200:
            models = response.json().get("models", [])
            print(f"Ollama: Running ({len(models)} models available)")
            return True
    except Exception:
        pass
    
    print("Ollama: Not running (optional, for AI planning)")
    return False


def run_checks():
    """Run all pre-flight checks."""
    print("=" * 50)
    print("JARVIS Pre-flight Checks")
    print("=" * 50)
    
    # Check Python version
    if not check_python_version():
        return False
    
    # Check packages
    if check_requirements():
        print("Packages: All installed ✓")
    else:
        return False
    
    # Check Ollama
    check_ollama()
    
    # Check .env
    env_path = os.path.join(os.path.dirname(__file__), 'src', '.env')
    if os.path.exists(env_path):
        print(f".env: Found ✓")
    else:
        print(f".env: Not found (using defaults)")
        print(f"  Copy src/.env.example to src/.env to configure")
    
    print("=" * 50)
    print("All checks passed! Ready to start.")
    print("=" * 50)
    return True


def main():
    args = sys.argv[1:]
    
    if "--check" in args:
        sys.exit(0 if run_checks() else 1)

    if not check_python_version():
        sys.exit(1)

    if not check_requirements():
        sys.exit(1)
    
    # Change to src directory for proper module resolution
    os.chdir(os.path.join(os.path.dirname(__file__), 'src'))
    
    # Import and run
    import uvicorn
    
    reload = "--dev" in args or "--reload" in args
    host = os.environ.get("JARVIS_API_HOST", "0.0.0.0")
    port = int(os.environ.get("JARVIS_API_PORT", "8000"))
    
    print(f"""
    ╔═══════════════════════════════════════════════════════════╗
    ║     JARVIS - Autonomous Developer Operating System        ║
    ║                      v2.0.0                               ║
    ╠═══════════════════════════════════════════════════════════╣
    ║  API:  http://{host}:{port}                               ║
    ║  Docs: http://{host}:{port}/docs                          ║
    ║                                                           ║
    ║  Press Ctrl+C to stop                                     ║
    ╚═══════════════════════════════════════════════════════════╝
    """)
    
    uvicorn.run(
        "jarvis.main:app",
        host=host,
        port=port,
        reload=reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
