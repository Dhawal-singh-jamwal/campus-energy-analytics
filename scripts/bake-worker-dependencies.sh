#!/usr/bin/env bash
set -euo pipefail

# Run on a fresh Amazon Linux 2023 x86_64 instance before creating the AMI.
dnf -y install python3-pip
python3 -m venv /opt/campus-energy-venv
/opt/campus-energy-venv/bin/python -m pip install 'boto3>=1.34,<2'
/opt/campus-energy-venv/bin/python -c 'import boto3; print(boto3.__version__)'
