#!/bin/bash
# EC2 Instance Setup Script for GBIF Global Wetlands Pipeline
# Run this script on a fresh EC2 instance (Amazon Linux 2023)

set -e  # Exit on error

echo "=========================================="
echo "GBIF Global Wetlands - EC2 Setup"
echo "=========================================="
echo ""

# Update system
echo "[1/6] Updating system packages..."
sudo yum update -y

# Install Docker
echo "[2/6] Installing Docker..."
sudo yum install -y docker
sudo systemctl start docker
sudo systemctl enable docker
sudo usermod -a -G docker $USER

# Install Git
echo "[3/6] Installing Git..."
sudo yum install -y git

# Verify AWS CLI (should be pre-installed on Amazon Linux 2023)
echo "[4/6] Verifying AWS CLI..."
aws --version

# Test S3 access
echo "[5/6] Testing S3 access..."
echo "  - Testing GBIF public bucket..."
aws s3 ls s3://gbif-open-data-ap-southeast-2/occurrence/2023-01-01/ --no-sign-request | head -n 3

echo "  - Testing project bucket..."
aws s3 ls s3://csdr-gbif-global-wetlands/

# Clone repository (if not already present)
echo "[6/6] Repository setup..."
if [ -d "gbif-global-wetlands" ]; then
    echo "  Repository already exists at ~/gbif-global-wetlands"
else
    echo "  Repository will need to be cloned or copied to this instance"
    echo "  Options:"
    echo "    a) Clone from GitHub: git clone <repo-url>"
    echo "    b) Copy from local: scp -r -i <key> /local/path user@instance:~/"
fi

echo ""
echo "=========================================="
echo "Setup Complete!"
echo "=========================================="
echo ""
echo "IMPORTANT: Log out and back in for Docker group changes to take effect:"
echo "  exit"
echo "  ssh -i <your-key.pem> ec2-user@<instance-ip>"
echo ""
echo "Next steps:"
echo "  1. Copy/clone the project repository to this instance"
echo "  2. cd gbif-global-wetlands"
echo "  3. Update config.yaml with your test folder name"
echo "  4. Build Docker image: docker build -t gbif-wetlands ."
echo "  5. Run the pipeline (see QUICKSTART.md)"
echo ""
