# One-click helper to install & launch Food Agent on MuMu "母体-1" (port 16416).
# Note: The app uses MuMu's built-in host bridge (http://10.0.2.2:8000) with smart NO_PROXY,
# so it reaches local FastAPI (:8000) automatically even without `adb reverse`.
$ErrorActionPreference = "Continue"
$Serial = "127.0.0.1:16416"

adb connect $Serial
$ApkPath = Join-Path $PSScriptRoot "app\build\outputs\apk\debug\app-debug.apk"
if (Test-Path $ApkPath) {
    adb -s $Serial install -r $ApkPath
    adb -s $Serial shell am start -n com.foodagent.app/.MainActivity
    Write-Host "Food Agent installed and launched on MuMu ($Serial)!" -ForegroundColor Green
} else {
    Write-Host "APK not found at $ApkPath. Run .\gradlew.bat assembleDebug first." -ForegroundColor Yellow
}
