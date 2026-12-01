# 費用系統 FE2：在跳板機（可上 GitHub、可 ssh 到主機）點兩下，抓最新版推到主機安裝或升級。
# 主機完全沒有外網，所以由這台代抓：GitHub 公開 repo → 這台 → ssh 傳到主機 → 主機上跑 install.sh（第一次）或 update.sh（之後）。
# 第一次會問主機 IP（記在 clfee_push.conf，不是機密）；每次會問一次 root 密碼（打在 ssh 自己的提示，這支程式碰不到密碼）。
# -Check：只檢查主機能不能裝（install.sh --check），什麼都不改。第一次上新主機前先跑一次。
# -Branch：要裝哪一版，可以填分支、tag 或 commit（例：退回舊版時填舊的 commit）。
param([string]$Branch = 'main', [string]$Repo = 'alienid4/CL_FEE', [switch]$Check)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'          # PowerShell 5.1 顯示進度條會讓下載慢很多
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$here = $PSScriptRoot
$log = Join-Path $here 'clfee_push_log.txt'
function Say($m) {
  Write-Host $m
  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) -Encoding UTF8 } catch { }
}

if ($Branch -notmatch '^[A-Za-z0-9._/-]+$' -or $Repo -notmatch '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$') { Say 'FAIL 參數不對'; exit 1 }
# 優先用 Windows 內建的 OpenSSH（Git／Cygwin 帶的 ssh 在輸入被導向時常讀不到密碼）
$ssh = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
if (-not (Test-Path -LiteralPath $ssh)) { $c = Get-Command ssh -ErrorAction SilentlyContinue; if ($c) { $ssh = $c.Source } else { $ssh = $null } }
if (-not $ssh) { Say 'FAIL 這台沒有 ssh 指令（Windows 設定 → 選用功能 → 新增「OpenSSH 用戶端」）'; exit 1 }

Write-Host '=== 費用系統 FE2：安裝／升級到主機 ==='
# 1) 主機 IP（問一次）
$conf = Join-Path $here 'clfee_push.conf'
$Hst = ''
if (Test-Path -LiteralPath $conf) { $Hst = ([string](Get-Content -LiteralPath $conf -TotalCount 1)).Trim() }
if (-not $Hst) { $Hst = ([string](Read-Host '要裝費用系統的主機 IP（例如 .14 那台）')).Trim() }
if ($Hst -notmatch '^[A-Za-z0-9.-]+$') { Say ('FAIL 主機 IP 格式不對：' + $Hst + '；刪掉 ' + $conf + ' 再跑一次重填'); exit 1 }
if (-not (Test-Path -LiteralPath $conf)) { Set-Content -LiteralPath $conf -Value $Hst -Encoding ASCII }

# 2) 查 GitHub 上最新的那一版（固定到 commit，下載的就是這一版，不會中途變動）
try {
  $cm = Invoke-RestMethod ('https://api.github.com/repos/' + $Repo + '/commits/' + $Branch) -Headers @{ 'User-Agent' = 'clfee-push' } -TimeoutSec 60
} catch { Say ('FAIL 查不到 GitHub 上的版本：' + $_.Exception.Message); exit 1 }
$sha1 = [string]$cm.sha
if ($sha1 -notmatch '^[0-9a-f]{40}$') { Say 'FAIL GitHub 回傳的版本編號不對'; exit 1 }
$when = [string]$cm.commit.committer.date
$msg = (([string]$cm.commit.message) -split "`n")[0]

# 3) 下載（每次用全新的資料夾，不會混到上次的舊檔）
$work = Join-Path $here 'clfee_dl'
if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
New-Item -ItemType Directory -Force -Path $work | Out-Null
$tgz = Join-Path $work 'clfee.tar.gz'
Write-Host '下載中…'
try {
  Invoke-WebRequest ('https://codeload.github.com/' + $Repo + '/tar.gz/' + $sha1) -OutFile $tgz -UseBasicParsing -TimeoutSec 300
} catch { Say ('FAIL 下載失敗：' + $_.Exception.Message); exit 1 }
$len = (Get-Item -LiteralPath $tgz).Length
if ($len -lt 1MB) { Say ('FAIL 下載到的檔案太小（' + $len + ' bytes），不是完整的程式包'); exit 1 }
# 用 Windows 內建 tar 確認壓縮檔完整，順便讀出版號
$ver = '（讀不到）'
$tar = Join-Path $env:WINDIR 'System32\tar.exe'
if (Test-Path -LiteralPath $tar) {
  $list = @(& $tar -tzf $tgz 2>$null)
  if ($LASTEXITCODE -ne 0 -or $list.Count -eq 0) { Say 'FAIL 下載到的壓縮檔是壞的（下載中斷？），再跑一次'; exit 1 }
  $top = ((@($list | Where-Object { $_ -match '^[^/]+/' }) | Select-Object -First 1) -split '/')[0]   # 第一項是 GitHub 的 pax_global_header，不是程式資料夾
  $mainPy = & $tar -xzOf $tgz ($top + '/app/main.py') 2>$null
  $hit = $mainPy | Select-String -Pattern '^BACKEND_BUILD = "(v[0-9.]+)' | Select-Object -First 1
  if ($hit) { $ver = $hit.Matches[0].Groups[1].Value }
} else { Write-Host '（這台沒有 tar.exe，略過壓縮檔檢查；主機上解壓縮時還會再檢查一次）' }
$sha = (Get-FileHash -LiteralPath $tgz -Algorithm SHA256).Hash.ToLower()

# 4) 給人確認一次再動主機
Write-Host ''
Write-Host ('  系統　　：費用系統 FE2（' + $Repo + '）')
Write-Host ('  目標主機：' + $Hst + '　（要換主機：刪掉 ' + $conf + '）')
Write-Host ('  要裝的版：' + $ver + '　commit ' + $sha1.Substring(0, 12) + '　' + $when)
Write-Host ('  說明　　：' + $msg)
if ($Check) { Write-Host '  這次只「檢查」主機能不能裝，不會改任何東西' }
else { Write-Host '  主機沒裝過會「安裝」，裝過會「升級」（升級前自動備份資料庫，新版起不來會自動退回）' }
# 主機指紋：這台以前連過（known_hosts 有記）就嚴格比對，對不上就停；第一次連才記下來
$kh = Join-Path $env:USERPROFILE '.ssh\known_hosts'
$known = $false
try { $ssk = Join-Path (Split-Path $ssh) 'ssh-keygen.exe'; if (Test-Path -LiteralPath $ssk) { & $ssk -F $Hst -f $kh *> $null; $known = ($LASTEXITCODE -eq 0) } } catch { }
$hostCheck = 'accept-new'
if ($known) { $hostCheck = 'yes' }
else { Write-Host '  第一次從這台連這個主機：ssh 會記下主機指紋，之後指紋變了就會擋下（防冒充）' }
$ok = ([string](Read-Host '確定要做請打 Y')).Trim()
if ($ok -ne 'Y' -and $ok -ne 'y') { Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue; Say '取消，主機沒有任何變動'; exit 1 }

# 5) 傳到主機、核對、解開、安裝或升級（只問一次 root 密碼）
#    主機上：每次用自己的暫存資料夾（結束自動清掉）；完整輸出另存 /root/clfee_push_last.log
$src = $sha1.Substring(0, 12) + ' ' + ($when -replace '[^0-9TZ:-]', '')
# 誰做的：跳板機上的 Windows 帳號與電腦名稱，寫進主機的部署紀錄（root 直接登入沒有 SUDO_USER 可記）
$op = (($env:USERDOMAIN + '\' + $env:USERNAME + '@' + $env:COMPUTERNAME) -replace '[^A-Za-z0-9._@\\-]', '_')
$op = $op.Replace('\', '/')
$remote = 'set -o pipefail; umask 077; D=$(mktemp -d /root/clfee_push.XXXXXX) || exit 4; trap ''rm -rf $D'' EXIT; ' +
  'cat > $D/p.tgz || exit 4; ' +
  '[ "$(sha256sum $D/p.tgz | cut -c1-64)" = ' + $sha + ' ] || { echo SHA256-MISMATCH; exit 42; }; ' +
  'tar --no-same-owner -xzf $D/p.tgz -C $D || exit 4; S=$(ls -d $D/*/ | head -n1); echo ' + $src + ' > ${S}.clfee_source; cd $S || exit 4; ' +
  'if [ -f /opt/clfee/clfee.env ] && [ -x /opt/clfee/app/venv/bin/python ]; then A=update.sh; R=; ' +
  'elif [ -f /opt/clfee/clfee.env ]; then A=install.sh; R=--repair; else A=install.sh; R=; fi; ' +
  $(if ($Check) { 'A=install.sh; R=--check; ' } else { '' }) +
  'export CLFEE_OPERATOR=' + $op + '; ' +
  'bash deploy/linux/$A $R 2>&1 | tee /root/clfee_push_last.log'
Write-Host ('連到 ' + $Hst + '：請輸入 root 密碼')
$sshArgs = '-o StrictHostKeyChecking=' + $hostCheck + ' -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=6 root@' + $Hst + ' "' + $remote.Replace('"', '\"') + '"'
$p = Start-Process $ssh -ArgumentList $sshArgs -RedirectStandardInput $tgz -NoNewWindow -Wait -PassThru
$rc = $p.ExitCode
Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
$tag = $ver + ' commit ' + $sha1.Substring(0, 12) + ' sha256 ' + $sha.Substring(0, 16)
if ($rc -eq 0 -and $Check) { Say ('OK 主機 ' + $Hst + ' 檢查通過，可以安裝（這次沒有改任何東西）') }
elseif ($rc -eq 0) { Say ('OK 主機 ' + $Hst + ' 已裝好／升級好 ' + $tag + '。網址看上面「網址：」那一行；第一次安裝的密碼在主機上：cat /root/clfee_初始密碼_*.txt') }
elseif ($rc -eq 42) { Say ('FAIL 傳到主機的檔案跟下載的不一樣（傳輸壞掉），主機沒有變動，再跑一次 ' + $tag) }
elseif ($rc -eq 255) { Say 'FAIL ssh 沒連上：可能是 IP 不對、防火牆擋 port 22、root 密碼不對、主機不允許 root 用密碼登入，或主機指紋跟上次不一樣（被冒充或主機重裝過，先跟系統管理員確認）。主機沒有變動。' }
else { Say ('FAIL 主機上安裝／升級沒成功（結束碼 ' + $rc + '）' + $tag + '。完整訊息存在主機的 /root/clfee_push_last.log，把它給開發者') }
exit $rc
