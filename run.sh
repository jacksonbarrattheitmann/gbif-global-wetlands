#!/bin/bash
# Wrapper script to run the GBIF Global Wetlands pipeline
# Run this script on EC2 instance after Docker image is built

set -e

echo "=========================================="
echo "GBIF Global Wetlands Pipeline"
echo "=========================================="
echo ""

# Check if Docker image exists
if ! docker images | grep -q gbif-wetlands; then
    echo "ERROR: Docker image 'gbif-wetlands' not found!"
    echo "Please build the image first:"
    echo "  docker build -t gbif-wetlands ."
    exit 1
fi

# Check if config.yaml exists
if [ ! -f "config.yaml" ]; then
    echo "ERROR: config.yaml not found in current directory!"
    echo "Please make sure you're in the project root directory."
    exit 1
fi

# Parse command line arguments
RUN_MODE="full"
BACKGROUND=false

while [[ $# -gt 0 ]]; do
    case $1 in
        --skip-vectorization)
            SKIP_VECTORIZATION="--skip-vectorization"
            shift
            ;;
        --skip-gbif-processing)
            SKIP_GBIF_PROCESSING="--skip-gbif-processing"
            shift
            ;;
        --skip-output-generation)
            SKIP_OUTPUT_GENERATION="--skip-output-generation"
            shift
            ;;
        --background|-d)
            BACKGROUND=true
            shift
            ;;
        --help|-h)
            echo "Usage: ./run.sh [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --skip-vectorization       Skip wetland vectorization step"
            echo "  --skip-gbif-processing     Skip GBIF processing step"
            echo "  --skip-output-generation   Skip output generation step"
            echo "  --background, -d           Run in background (detached mode)"
            echo "  --help, -h                 Show this help message"
            echo ""
            echo "Examples:"
            echo "  ./run.sh                                    # Run full pipeline"
            echo "  ./run.sh --background                       # Run in background"
            echo "  ./run.sh --skip-vectorization               # Skip first step"
            echo "  ./run.sh --skip-vectorization --skip-gbif-processing  # Only generate outputs"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            echo "Use --help to see available options"
            exit 1
            ;;
    esac
done

# Build Docker run command
DOCKER_CMD="docker run"

if [ "$BACKGROUND" = true ]; then
    DOCKER_CMD="$DOCKER_CMD -d --name gbif-pipeline"
    echo "Running in background mode..."
    echo "To view logs: docker logs -f gbif-pipeline"
    echo "To stop: docker stop gbif-pipeline"
    echo ""
else
    echo "Running in foreground mode (logs will appear below)..."
    echo ""
fi

DOCKER_CMD="$DOCKER_CMD \
  -v $(pwd)/config.yaml:/app/config.yaml \
  -v $(pwd)/pipeline.log:/app/pipeline.log \
  gbif-wetlands \
  python3 src/run_pipeline.py --config config.yaml"

# Add skip flags if specified
if [ -n "$SKIP_VECTORIZATION" ]; then
    DOCKER_CMD="$DOCKER_CMD $SKIP_VECTORIZATION"
fi
if [ -n "$SKIP_GBIF_PROCESSING" ]; then
    DOCKER_CMD="$DOCKER_CMD $SKIP_GBIF_PROCESSING"
fi
if [ -n "$SKIP_OUTPUT_GENERATION" ]; then
    DOCKER_CMD="$DOCKER_CMD $SKIP_OUTPUT_GENERATION"
fi

# Show what we're about to run
echo "Executing: $DOCKER_CMD"
echo ""

# Run the pipeline
eval $DOCKER_CMD

# If running in background, show status
if [ "$BACKGROUND" = true ]; then
    echo ""
    echo "Pipeline started successfully!"
    echo "Container ID: $(docker ps -q -f name=gbif-pipeline)"
    echo ""
    echo "Useful commands:"
    echo "  docker logs -f gbif-pipeline    # View logs"
    echo "  docker ps                       # Check status"
    echo "  docker stop gbif-pipeline       # Stop pipeline"
fi
