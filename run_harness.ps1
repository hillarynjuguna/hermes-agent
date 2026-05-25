# ============================================================
# Hermes Telegram Harness — PowerShell Runner
# Multi-provider agentic bot with MCP tools
# ============================================================

$HARNESS_DIR = "C:\Users\jacef\.gemini\antigravity-ide\scratch\hermes-telegram-harness"
$HERMES_HOME = "$HARNESS_DIR\.hermes"

# --- HERMES HOME ---
$env:HERMES_HOME = $HERMES_HOME

# --- Load API keys from local .env file if it exists ---
$DOTENV_PATH = "$HARNESS_DIR\.env"
if (Test-Path $DOTENV_PATH) {
    Write-Host "Loading environment variables from local .env file..." -ForegroundColor Yellow
    Get-Content $DOTENV_PATH | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $key, $value = $line.Split("=", 2)
            $env:($key.Trim()) = $value.Trim().Trim('"').Trim("'")
        }
    }
} else {
    Write-Host "Warning: No .env file found at $DOTENV_PATH. Please ensure environment variables are set." -ForegroundColor Red
}

# --- Default Fallback placeholders if not set in environment ---
if (-not $env:TELEGRAM_ALLOW_ALL_USERS) { $env:TELEGRAM_ALLOW_ALL_USERS = "true" }

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  Hermes Telegram Harness v1" -ForegroundColor Cyan
Write-Host "  Primary: Groq (llama-3.3-70b)" -ForegroundColor Green
Write-Host "  Fallbacks: Gemini -> Mistral -> OpenRouter" -ForegroundColor Yellow
Write-Host "  MCP: filesystem, browser, sqlite, github" -ForegroundColor Magenta
Write-Host "========================================" -ForegroundColor Cyan

# Launch gateway
& "$HARNESS_DIR\.venv\Scripts\python.exe" -m hermes_cli.main gateway run
