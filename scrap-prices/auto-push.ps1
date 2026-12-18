$dir = "I:\JieTu\scrap-prices"
Set-Location $dir

git add .
$changes = git status --porcelain
if ($changes) {
    $msg = "chore: auto sync $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
    git commit -m $msg
    git push origin main
}