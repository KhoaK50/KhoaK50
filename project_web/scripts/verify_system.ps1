$ErrorActionPreference = "Stop"

$Root = "D:\Programming_language\project_web"
$Backend = Join-Path $Root "backend_v2"
$Admin = Join-Path $Root "admin_v2"

Write-Host "=== [1/6] Backend pytest (unit + IDOR + SE hardening + AST invariants) ==="
Push-Location $Backend
try {
    python -m pytest -q --tb=short
    if ($LASTEXITCODE -ne 0) {
        throw "Backend pytest failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "`n=== [2/6] Frontend JS syntax check (node --check) ==="
$jsFiles = Get-ChildItem (Join-Path $Root "frontend_v2\js") -Recurse -File -Filter *.js |
    Where-Object { $_.FullName -notmatch '[\\/]vendor[\\/]' }
$jsErrors = 0
foreach ($jf in $jsFiles) {
    node --check $jf.FullName
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Syntax error: $($jf.FullName)"
        $jsErrors++
    }
}
if ($jsErrors -gt 0) {
    throw "Frontend JS syntax check failed ($jsErrors errors)"
}
Write-Host "JS syntax check: $($jsFiles.Count)/$($jsFiles.Count) valid (0 errors)"

Write-Host "`n=== [3/6] Frontend LaTeX parser tests (test_latex_helpers.js) ==="
Push-Location $Root
try {
    node test_latex_helpers.js
    if ($LASTEXITCODE -ne 0) {
        throw "test_latex_helpers.js failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "`n=== [4/6] Frontend i18n JSON parse, key parity & zero em-dash check ==="
@'
import json, os, sys

root = r'D:\Programming_language\project_web'
vi_path = os.path.join(root, 'frontend_v2', 'locales', 'vi.json')
en_path = os.path.join(root, 'frontend_v2', 'locales', 'en.json')

vi = json.load(open(vi_path, encoding='utf-8'))
en = json.load(open(en_path, encoding='utf-8'))

def flatten(obj, prefix=''):
    keys = set()
    for k, v in obj.items():
        nk = f'{prefix}.{k}' if prefix else k
        if isinstance(v, dict):
            keys |= flatten(v, nk)
        else:
            keys.add(nk)
    return keys

vk, ek = flatten(vi), flatten(en)
only_vi = sorted(vk - ek)
only_en = sorted(ek - vk)
print(f"i18n parity: vi={len(vk)}, en={len(ek)}, only_vi={len(only_vi)}, only_en={len(only_en)}")
if only_vi or only_en:
    print("Only in vi:", only_vi)
    print("Only in en:", only_en)
    sys.exit(1)

check_files = [
    vi_path,
    en_path,
    os.path.join(root, 'backend_v2', 'vectoria_api', 'core', 'errors.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'database.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'middleware', 'auth.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'routes', 'admin_moderation.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'routes', 'comment.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'routes', 'health.py'),
    os.path.join(root, 'backend_v2', 'vectoria_api', 'routes', 'learning_path.py'),
    os.path.join(root, 'backend_v2', 'tests', 'test_idor.py'),
    os.path.join(root, 'backend_v2', 'tests', 'test_persona_simulation.py'),
    os.path.join(root, 'backend_v2', 'tests', 'test_se_hardening.py'),
    os.path.join(root, 'test_latex_helpers.js'),
    os.path.join(root, 'frontend_v2', 'js', 'utils', 'global-search.js'),
    os.path.join(root, 'frontend_v2', 'js', 'utils', 'i18n.js'),
    os.path.join(root, 'scripts', 'restore_from_git_backup.ps1'),
    os.path.join(root, 'scripts', 'verify_system.ps1'),
]
em_dash = '\u2014'
bad_em = []
for cf in check_files:
    if os.path.isfile(cf):
        txt = open(cf, encoding='utf-8').read()
        if em_dash in txt:
            bad_em.append(os.path.relpath(cf, root))
if bad_em:
    print("Em-dash detected in:", bad_em)
    sys.exit(1)
print("Zero em-dash check: PASS")
'@ | python -
if ($LASTEXITCODE -ne 0) {
    throw "i18n or em-dash check failed with exit code $LASTEXITCODE"
}

Write-Host "`n=== [5/6] Admin oxlint ==="
Push-Location $Admin
try {
    npm run lint
    if ($LASTEXITCODE -ne 0) {
        throw "Admin lint failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "`n=== [6/6] Admin Vite build ==="
Push-Location $Admin
try {
    npm run build
    if ($LASTEXITCODE -ne 0) {
        throw "Admin build failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

Write-Host "`nALL 6 VERIFICATION GATES PASSED."
exit 0
