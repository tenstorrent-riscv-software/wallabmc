# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# With CONFIG_APP_HTTP=n plain HTTP redirects to the same URL over HTTPS.
# host is the address or hostname to connect to, addr the IP address that
# resolves to, which the BMC redirects to when the Host header isn't usable.
# Run without --location so the 308 itself is checked, eg:
#   hurl --variable host=192.168.1.110 --variable addr=192.168.1.110 \
#        --variable user=admin:admin --test scripts/test-redirect.hurl

# Web UI
GET http://{{host}}/
HTTP 308
[Asserts]
header "Location" == "https://{{host}}/"

# Redfish, the port in the Host header is dropped
GET http://{{host}}:80/redfish/v1/Managers
HTTP 308
[Asserts]
header "Location" == "https://{{host}}/redfish/v1/Managers"

# The longest Host that's captured, HTTP_SERVER_MAX_HEADER_LEN - 1 characters
GET http://{{host}}/redfish/v1
Host: bmc-001.rack-12.row-03.datacenter-1.example.com
HTTP 308
[Asserts]
header "Location" == "https://bmc-001.rack-12.row-03.datacenter-1.example.com/redfish/v1"

# A longer Host isn't captured, so the redirect goes to the address the
# client connected to
GET http://{{host}}/redfish/v1
Host: bmc-001.rack-12.row-03.datacenter-12.example.com
HTTP 308
[Asserts]
header "Location" == "https://{{addr}}/redfish/v1"

# 308 not 301/302, so clients repeat the method and body
POST http://{{host}}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset
Content-Type: application/json
```
{ "ResetType": "Bogus" }
```
HTTP 308
[Asserts]
header "Location" == "https://{{host}}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset"

# Following the redirect with the body gets the HTTPS answer
POST http://{{host}}/redfish/v1/Systems/system/Actions/ComputerSystem.Reset
Content-Type: application/json
[Options]
insecure: true
location-trusted: true
user: {{user}}
```
{ "ResetType": "Bogus" }
```
HTTP 400

# HEAD isn't redirected, the server would answer it without the callback
HEAD http://{{host}}/redfish/v1
HTTP 405
