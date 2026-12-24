# 本轮专属入口。身份与地址由平台提供，不接受认证参数。
param(
    [Parameter(Mandatory)][ValidateSet('Search','People','Issue','Targets','Submit','Request','Review','Changelog','RenderedComment')][string]$Action,
    [string]$Query, [string]$IssueKey, [int]$StartAt = 0, [string]$File,
    [ValidateSet('GET','POST','PUT','DELETE')][string]$Method = 'GET',
    [ValidateSet('confirmed','invalid','defer')][string]$Decision,
    [string]$Suffix = '', [string]$Body, [string]$CommentId
)
$ErrorActionPreference = 'Stop'
function Get-IssuePeople($issue, $username) {
    $developers = $null
    $field = @($issue.names.PSObject.Properties | Where-Object {
        $_.Name -cmatch '^customfield_[0-9]+$' -and $_.Value -ceq '开发人'
    })
    if ($field.Count -eq 1) {
        $property = $issue.fields.PSObject.Properties[$field[0].Name]
        if ($null -ne $property) {
            $developers = @()
            foreach ($user in $property.Value) {
                if ([string]::IsNullOrWhiteSpace($user.displayName)) { $developers = $null; break }
                $developers += $user.displayName
            }
        }
    }

    $assignedBy = $null
    $assignee = $issue.fields.assignee
    $log = $issue.changelog
    # 缺页时无法证明看到的是最近一次分配。只按账号身份匹配，不用显示名猜测。
    if ($assignee.name -ceq $username -and $null -ne $log.histories -and
        $log.startAt -eq 0 -and $log.total -eq $log.histories.Count) {
        $changes = foreach ($history in $log.histories) {
            foreach ($item in $history.items) {
                if ($item.fieldId -eq 'assignee' -or $item.field -eq 'assignee') {
                    [pscustomobject]@{Time=[datetimeoffset]$history.created; Id=[long]$history.id;
                                      Target=$item.to; Author=$history.author.displayName}
                }
            }
        }
        $latest = $changes | Sort-Object Time,Id -Descending | Select-Object -First 1
        if ($latest.Target -and $latest.Target -cin @($assignee.key, $assignee.name, $assignee.accountId) -and
            ![string]::IsNullOrWhiteSpace($latest.Author)) {
            $assignedBy = $latest.Author
        }
    }
    return @{developers=$developers; assignedBy=$assignedBy}
}

try {
    $account = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'account.json') -Raw | ConvertFrom-Json
    if ($Action -eq 'Review') {
        if ($account.collector -or !$Decision) { throw 'scope' }
        $argsMap = @{Uri=$account.intake;Headers=@{Authorization='Bearer '+$account.capability};
                     MaximumRedirection=0;TimeoutSec=30;Method='POST';ContentType='application/json';
                     Body=(@{decision=$Decision}|ConvertTo-Json)}
    } elseif ($Action -in 'Targets','Submit') {
        if (!$account.collector) { throw 'scope' }
        $headers = @{Authorization = 'Bearer ' + $account.capability}
        $argsMap = @{Uri=$account.intake;Headers=$headers;MaximumRedirection=0;TimeoutSec=30}
        if ($Action -eq 'Submit') {
            $argsMap.Method = 'POST'
            $argsMap.ContentType = 'application/json; charset=utf-8'
            $argsMap.Body = [IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $File).Path)
        }
    } else {
        $headers = @{Authorization = 'Bearer ' + $account.token}
        if ($Action -eq 'Search') {
            if (!$account.collector -or !$Query -or $StartAt -lt 0) { throw 'scope' }
            $path = '/rest/api/2/search?maxResults=100&startAt=' + $StartAt + '&jql=' + [uri]::EscapeDataString($Query)
        } elseif ($Action -eq 'People') {
            if (!$account.collector -or $IssueKey -cnotmatch '\A[A-Z][A-Z0-9_]{0,110}-[1-9][0-9]{0,15}\z') { throw 'scope' }
            $path = '/rest/api/2/issue/' + $IssueKey + '?expand=names,changelog&updateHistory=false'
        } else {
            if ($account.collector -or !$account.issueKey) { throw 'scope' }
            if ($Suffix -and $Suffix -notmatch '^(/[a-zA-Z0-9_-]+)+$') { throw 'path' }
            $path = '/rest/api/2/issue/' + $account.issueKey + $Suffix
            if ($Action -in 'Changelog','RenderedComment') {
                if ($Method -ne 'GET' -or $Suffix -or $Body -or $IssueKey) { throw 'scope' }
                if ($Action -eq 'Changelog') {
                    $path += '?expand=changelog&updateHistory=false'
                } else {
                    if ($CommentId -notmatch '\A[1-9][0-9]*\z') { throw 'comment' }
                    $path += '/comment/' + $CommentId + '?expand=renderedBody'
                }
            }
        }
        $argsMap = @{Uri=($account.server+$path);Headers=$headers;MaximumRedirection=0;TimeoutSec=30}
        if ($Action -eq 'Request') {
            if ($Method -ne 'GET') {
                $review=Invoke-RestMethod -Uri $account.intake -Headers @{Authorization='Bearer '+$account.capability} -MaximumRedirection 0 -TimeoutSec 30
                if ($review.decision -ne 'confirmed') { throw 'review' }
            }
            $argsMap.Method=$Method
            if ($Body) { $argsMap.ContentType='application/json; charset=utf-8'; $argsMap.Body=$Body }
        }
    }
    if ($Action -eq 'People') {
        $issue = Invoke-RestMethod @argsMap
        if ($issue.key -cne $IssueKey) { throw 'issue' }
        Get-IssuePeople $issue $account.username | ConvertTo-Json -Depth 4
    } else {
        Invoke-RestMethod @argsMap | ConvertTo-Json -Depth 50
    }
} catch {
    Write-Error '本轮接口调用失败，请核验参数、连接、权限及上次操作结果。' -ErrorAction Continue
    exit 1
}
