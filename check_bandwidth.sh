#!/bin/bash

# Target interface
INTERFACE="ens4"

# Set warning threshold in Megabytes (800MB)
THRESHOLD=800

# Get current month's outbound (TX) traffic from vnstat JSON schema
CURRENT_TX_KB=$(vnstat --json m | jq -r --arg iface "$INTERFACE" '.interfaces[] | select(.name==$iface) | .traffic.months[] | select(.date.year == '$(date +%Y)' and .date.month == '$(date +%m | sed 's/^0//')') | (.tx + .current.tx)' 2>/dev/null)

# Correct structural check if arrays are object mappings
if [ -z "$CURRENT_TX_KB" ] || [ "$CURRENT_TX_KB" == "null" ]; then
    # Fallback to alternate robust direct string parsing if JSON components misalign
    CURRENT_TX_MB=$(vnstat --oneline | cut -d';' -f10 | sed 's/ MiB//' | cut -d'.' -f1)
else
    # Convert structural KB data to MB
    CURRENT_TX_MB=$((CURRENT_TX_KB / 1024))
fi

# -------------------------------------------------------------
# TERMINAL OUTPUT (For your manual checks)
# -------------------------------------------------------------
echo -e "\n\e[1;34m[GCP Always Free Network Meter]\e[0m"
echo -e "Current Monthly Outbound Traffic (TX): \e[1;32m${CURRENT_TX_MB} MB\e[0m"
echo -e "Alert Trigger Threshold:               ${THRESHOLD} MB"
echo -e "Absolute Billing Limit:                1024 MB (1 GB)"

# Calculate remaining buffer safely
REMAINING=$((THRESHOLD - CURRENT_TX_MB))
if [ $REMAINING -gt 0 ]; then
    echo -e "Safe allowance remaining:              \e[1;32m${REMAINING} MB\e[0m\n"
else
    echo -e "Safe allowance remaining:              \e[1;31m0 MB (Threshold Crossed!)\e[0m\n"
fi
