$activeAdapters = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' })
$activeAdapters | Select-Object Name, InterfaceDescription, LinkSpeed, MediaConnectionState | Format-Table -AutoSize
Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.InterfaceIndex -in $activeAdapters.ifIndex } |
    Select-Object InterfaceAlias, IPAddress, PrefixLength |
    Format-Table -AutoSize
