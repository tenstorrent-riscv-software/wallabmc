# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Redfish tests of the board muxes, for a board that has some: its manager
# then links a Muxes collection, and test-redfish.sh runs this file when it
# does. The target is given by the "base" variable, as for test.hurl, eg:
#   hurl --variable base=https://192.168.1.110 --insecure --location-trusted \
#        -u admin:admin --test scripts/test-muxes.hurl

# Requires a host console behind a mux (the Atlantis boards, the P550 and
# the Nucleo Atlantis variant), whose SerialInterface then tells the mux
# and whether it is on its route.
GET {{base}}/redfish/v1/Managers/bmc/SerialInterfaces/Host
HTTP 200
[Asserts]
jsonpath "$.Oem.WallaBMC.Mux['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART"
jsonpath "$.Oem.WallaBMC.MuxRoute" == "BMC"
jsonpath "$.Oem.WallaBMC.Connected" exists

# Requires a board with muxes (the Atlantis boards, the P550 and the Nucleo
# Atlantis variant), which all have a "UART" mux. The PATCH puts it back on
# the route it is on.
GET {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes
HTTP 200
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes"
jsonpath "$['@odata.type']" == "#WallaBMC.v1_0_0.MuxCollection"
jsonpath "$.Members" count >= 1

GET {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART
HTTP 200
[Captures]
route: jsonpath "$.Route"
[Asserts]
header "Content-Type" == "application/json"
jsonpath "$['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART"
jsonpath "$['@odata.type']" == "#WallaBMC.v1_0_0.Mux"
jsonpath "$.Id" == "UART"
jsonpath "$.Routes" count >= 2
jsonpath "$.Routes" contains "BMC"
jsonpath "$.DefaultRoute" == "BMC"
jsonpath "$.HeldOnly" == false
jsonpath "$.Route" exists
jsonpath "$.ActiveRoute" == "{{route}}"
jsonpath "$.Owner" not exists

PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART
Content-Type: application/json
{
  "Route": "{{route}}"
}
HTTP 204

# A route the mux does not have, and a payload without one
PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART
Content-Type: application/json
{
  "Route": "nosuch"
}
HTTP 400
[Asserts]
jsonpath "$.error.message" contains "nosuch"

PATCH {{base}}/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes/UART
Content-Type: application/json
{
  "Name": "x"
}
HTTP 400

GET {{base}}/redfish/v1/Managers/bmc
HTTP 200
[Asserts]
jsonpath "$.Oem.WallaBMC.Muxes['@odata.id']" == "/redfish/v1/Managers/bmc/Oem/WallaBMC/Muxes"
