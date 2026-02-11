# Project instructions

## Background
This project analyzes global biodiversity patterns in wetlands by intersecting GBIF occurrence data (2000-2024) with the Zhang et al. (2023) global wetlands dataset. The goal is to identify which species observations occur in wetland habitats and summarize species' wetland vs. non-wetland habitat use patterns.

## Documentation Structure

The project uses a simplified 3-file documentation structure:

1. **helpers/project_plan.md** - Comprehensive product and design requirements for the project, including:
   - Tech stack and architecture decisions
   - Detailed geospatial analysis workflow
   - Processing steps and optimization strategies
   - Resource requirements and cost estimates

2. **README.md** - Complete user-facing documentation including:
   - Project overview and pipeline status
   - Local workstation setup instructions (SSH/terminal + Docker)
   - Portable root-path convention using `$HOME/gbif_global_wetlands`
   - One-time data sync from project S3 bucket to local storage
   - Configuration guide and performance tuning
   - Running the pipeline (testing and production)
   - Monitoring and troubleshooting from terminal

3. **helpers/fresh_instructions.md** - This file (session context for AI assistants)

## Familiarization
Before beginning to solve problems or implement solutions:
1. Read `helpers/project_plan.md` to understand the technical design and architecture
2. Read `README.md` to understand how to setup and run the pipeline
3. Familiarize with the repo structure and tech stack in `src/` directory

## How to wrap up a session or new feature
When prompted to "wrap up" the session or chat - update the key documentation files with any relevant new information, features or changes we've made:
- **Major features, architecture changes, or new optimizations** → Update `helpers/project_plan.md`
- **Setup/configuration changes or new instructions** → Update `README.md`
- **Do not update for minor function changes or aesthetic tweaks**
