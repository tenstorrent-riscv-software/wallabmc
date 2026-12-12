# Redfish API tests. The target is given by the "base" variable, eg:
#   hurl --variable base=https://192.168.1.110 --insecure --location-trusted \
#        -u admin:admin --test scripts/test.hurl
#
# --location-trusted follows the 308 to HTTPS when CONFIG_APP_HTTP=n, and
# resends the credentials across the change of scheme.

GET {{base}}/redfish
HTTP 200
[Asserts]
header "Content-Type" == "application/json"

GET {{base}}/redfish/
HTTP 200
[Asserts]
header "Content-Type" == "application/json"

GET {{base}}/redfish/v1
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$.AccountService['@odata.id']" == "/redfish/v1/AccountService"
jsonpath "$.SessionService['@odata.id']" == "/redfish/v1/SessionService"
jsonpath "$.Managers['@odata.id']" == "/redfish/v1/Managers"
jsonpath "$.Systems['@odata.id']" == "/redfish/v1/Systems"
jsonpath "$.Chassis['@odata.id']" == "/redfish/v1/Chassis"
jsonpath "$.Links.Sessions['@odata.id']" == "/redfish/v1/SessionService/Sessions"

GET {{base}}/redfish/v1/
HTTP 200
[Asserts]
header "Content-Type" == "application/json"

GET {{base}}/redfish/v1/Systems
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Systems"
jsonpath "$['@odata.type']" == "#ComputerSystemCollection.ComputerSystemCollection"
jsonpath "$.Name" == "Computer System Collection"
jsonpath "$.Members" count == 1

GET {{base}}/redfish/v1/Systems/system
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$.Name" == "WallaBMC Board"
jsonpath "$['@odata.id']" == "/redfish/v1/Systems/system"
jsonpath "$['@odata.type']" == "#ComputerSystem.v1_22_0.ComputerSystem"
jsonpath "$.Id" == "system"
jsonpath "$.UUID" == "38947555-7742-3448-3784-823347823834"
jsonpath "$.Name" == "WallaBMC Board"
jsonpath "$.PowerState" exists
jsonpath "$.SerialNumber" == "12345"
jsonpath "$.Actions['#ComputerSystem.Reset']['ResetType@Redfish.AllowableValues'][0]" == "On"

POST {{base}}/redfish
HTTP 405

POST {{base}}/redfish/v1
HTTP 405

POST {{base}}/redfish/v1/Systems
HTTP 405

POST {{base}}/redfish/v1/Systems/system
HTTP 405

# --- Additional endpoint coverage ---

GET {{base}}/redfish/v1/odata
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.context']" == "/redfish/v1/$metadata"
jsonpath "$.value" count >= 5
jsonpath "$.value" count <= 6

GET {{base}}/redfish/v1/$metadata
HTTP 200
[Asserts]
header "Content-Type" == "application/xml"
header "Content-Encoding" == "gzip"

GET {{base}}/redfish/v1/AccountService
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/AccountService"
jsonpath "$['@odata.type']" == "#AccountService.v1_10_0.AccountService"

GET {{base}}/redfish/v1/AccountService/Accounts
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/AccountService/Accounts"
jsonpath "$['@odata.type']" == "#ManagerAccountCollection.ManagerAccountCollection"
jsonpath "$.Members" count == 1

GET {{base}}/redfish/v1/AccountService/Accounts/1
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/AccountService/Accounts/1"
jsonpath "$['@odata.type']" == "#ManagerAccount.v1_9_0.ManagerAccount"
jsonpath "$.Id" == "1"
jsonpath "$.UserName" == "admin"
jsonpath "$.AccountTypes" count == 1
jsonpath "$.AccountTypes[0]" == "Redfish"

GET {{base}}/redfish/v1/SessionService
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/SessionService"
jsonpath "$['@odata.type']" == "#SessionService.v1_1_9.SessionService"
jsonpath "$.Id" == "SessionService"
jsonpath "$.Sessions['@odata.id']" == "/redfish/v1/SessionService/Sessions"

GET {{base}}/redfish/v1/SessionService/Sessions
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/SessionService/Sessions"
jsonpath "$['@odata.type']" == "#SessionCollection.SessionCollection"
jsonpath "$.Members" count == 0

GET {{base}}/redfish/v1/Managers
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers"
jsonpath "$['@odata.type']" == "#ManagerCollection.ManagerCollection"
jsonpath "$.Members" count == 1

GET {{base}}/redfish/v1/Managers/bmc
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc"
jsonpath "$['@odata.type']" == "#Manager.v1_11_0.Manager"
jsonpath "$.Id" == "bmc"
jsonpath "$.DateTime" exists
jsonpath "$.FirmwareVersion" exists
jsonpath "$.Oem.WallaBMC['@odata.type']" == "#WallaBMC.v1_0_0.WallaBMC"
jsonpath "$.SerialInterfaces['@odata.id']" == "/redfish/v1/Managers/bmc/SerialInterfaces"

GET {{base}}/redfish/v1/Managers/bmc/EthernetInterfaces
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/EthernetInterfaces"
jsonpath "$['@odata.type']" == "#EthernetInterfaceCollection.EthernetInterfaceCollection"
jsonpath "$.Members" count == 1

GET {{base}}/redfish/v1/Managers/bmc/EthernetInterfaces/eth0
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/EthernetInterfaces/eth0"
jsonpath "$['@odata.type']" == "#EthernetInterface.v1_5_0.EthernetInterface"
jsonpath "$.Id" == "eth0"
jsonpath "$.DHCPv4.DHCPEnabled" exists

GET {{base}}/redfish/v1/Managers/bmc/NetworkProtocol
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.type']" == "#ManagerNetworkProtocol.v1_9_0.ManagerNetworkProtocol"
jsonpath "$.Id" == "NetworkProtocol"

GET {{base}}/redfish/v1/Managers/bmc/SerialInterfaces
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/SerialInterfaces"
jsonpath "$['@odata.type']" == "#SerialInterfaceCollection.SerialInterfaceCollection"

GET {{base}}/redfish/v1/Chassis
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Chassis"
jsonpath "$['@odata.type']" == "#ChassisCollection.ChassisCollection"
jsonpath "$.Members" count == 1

GET {{base}}/redfish/v1/Chassis/1
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Chassis/1"
jsonpath "$['@odata.type']" == "#Chassis.v1_22_0.Chassis"
jsonpath "$.Id" == "1"
jsonpath "$.PowerState" exists

GET {{base}}/redfish/v1/Chassis/1/Sensors
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Chassis/1/Sensors"
jsonpath "$['@odata.type']" == "#SensorCollection.SensorCollection"

# Requires a host console and its websocket (absent on builds without a
# console node or with CONFIG_APP_WEB_TERMINAL_HOST_SERIAL=n).
GET {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/SerialInterfaces/Host"
jsonpath "$['@odata.type']" == "#SerialInterface.v1_3_0.SerialInterface"
jsonpath "$.Id" == "Host"
jsonpath "$.InterfaceEnabled" == true
jsonpath "$.Oem.WallaBMC['@odata.type']" == "#WallaBMC.v1_0_0.SerialInterface"
jsonpath "$.Oem.WallaBMC.WebSocketUri" == "/console/host"

# The console's baud rate: Oem.WallaBMC.BaudRate, with the devicetree's in
# DefaultBaudRate, and a PATCH of BitRate sets it, here to the rate it is at.
GET {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
HTTP 200
[Captures]
baud: jsonpath "$.Oem.WallaBMC.BaudRate"
[Asserts]
jsonpath "$.Oem.WallaBMC.BaudRate" isInteger
jsonpath "$.Oem.WallaBMC.DefaultBaudRate" isInteger

PATCH {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
Content-Type: application/json
{
  "BitRate": "{{baud}}"
}
HTTP 204

# Not a number of baud
PATCH {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
Content-Type: application/json
{
  "BitRate": "fast"
}
HTTP 400
[Asserts]
jsonpath "$.error.message" contains "fast"

# Requires a host console behind a mux (the Atlantis boards, the P550 and
# the Nucleo Atlantis variant), whose SerialInterface then tells the mux
# and whether it is on its route.
GET {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
HTTP 200
[Asserts]
jsonpath "$.Oem.WallaBMC.Mux['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart"
jsonpath "$.Oem.WallaBMC.MuxRoute" == "bmc"
jsonpath "$.Oem.WallaBMC.Connected" exists

# Requires a board with muxes (the Atlantis boards, the P550 and the Nucleo
# Atlantis variant), which all have a "Uart" mux. The PATCH puts it back on
# the route it is on.
GET {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes"
jsonpath "$['@odata.type']" == "#WallaBMC.v1_0_0.MuxCollection"
jsonpath "$.Members" count >= 1

GET {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart
HTTP 200
[Captures]
route: jsonpath "$.Route"
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart"
jsonpath "$['@odata.type']" == "#WallaBMC.v1_0_0.Mux"
jsonpath "$.Id" == "Uart"
jsonpath "$.Routes" count >= 2
jsonpath "$.Routes" contains "bmc"
jsonpath "$.DefaultRoute" == "bmc"
jsonpath "$.Route" exists
jsonpath "$.ActiveRoute" == "{{route}}"
jsonpath "$.Owner" not exists

PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart
Content-Type: application/json
{
  "Route": "{{route}}"
}
HTTP 204

# A route the mux does not have, and a payload without one
PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart
Content-Type: application/json
{
  "Route": "nosuch"
}
HTTP 400
[Asserts]
jsonpath "$.error.message" contains "nosuch"

PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/Uart
Content-Type: application/json
{
  "Name": "x"
}
HTTP 400

GET {{base}}/redfish/v1/Managers/bmc
HTTP 200
[Asserts]
jsonpath "$.Oem.WallaBMC.Muxes['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes"

# Requires the BMC shell's websocket (not built with
# CONFIG_APP_WEB_TERMINAL_BMC_SHELL=n).
GET {{base}}/redfish/v1/Managers/bmc
HTTP 200
[Asserts]
jsonpath "$.CommandShell.ServiceEnabled" == true
jsonpath "$.CommandShell.MaxConcurrentSessions" >= 1
jsonpath "$.CommandShell.ConnectTypesSupported[0]" == "Oem"
jsonpath "$.Oem.WallaBMC.CommandShellWebSocketUri" == "/console/bmc"

# Requires CONFIG_APP_SENSORS (absent on builds without sensor support).
GET {{base}}/redfish/v1/Chassis/1/Sensors/TempBmc
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Chassis/1/Sensors/TempBmc"
jsonpath "$['@odata.type']" == "#Sensor.v1_2_0.Sensor"
jsonpath "$.Id" == "TempBmc"
jsonpath "$.ReadingType" == "Temperature"
jsonpath "$.PhysicalContext" == "Manager"

# --- Error / method handling ---

# GET is not allowed on the reset action (POST only).
GET {{base}}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset
HTTP 405
[Asserts]
header "Allow" == "POST"

# Valid JSON but an unknown ResetType is rejected without touching power.
POST {{base}}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset
Content-Type: application/json
```
{ "ResetType": "Bogus" }
```
HTTP 400

# POST is not allowed on a GET-only collection.
POST {{base}}/redfish/v1/Managers
HTTP 405
[Asserts]
header "Allow" == "GET"

# Unknown resource paths return 404.
GET {{base}}/redfish/v1/Systems/bogus
HTTP 404
