# Performance Tuning Guide

## Understanding Worker Configuration

The pipeline uses **two different parallelization strategies** for different steps:

### 1. Wetland Vectorization (`parallel_workers`)

**Used in**: Step 1 - Vectorizing GeoTIFF tiles

```yaml
processing:
  parallel_workers: 8  # Number of parallel processes for tile vectorization
```

**What it does:**
- Creates separate Python processes to vectorize multiple tiles simultaneously
- Each process handles one tile at a time
- Uses `ProcessPoolExecutor` from Python's `concurrent.futures`

**Memory considerations:**
- Each tile vectorization is relatively small (~100-500 MB per tile)
- Can safely use higher values (8-16 workers)
- Limited mainly by CPU cores, not memory

**Recommendation:**
- Set to **number of CPU cores** on your instance
- r6i.2xlarge (8 vCPUs): `parallel_workers: 8`
- r6i.4xlarge (16 vCPUs): `parallel_workers: 16`
- r6i.8xlarge (32 vCPUs): `parallel_workers: 32`

---

### 2. GBIF Processing (`dask_workers` & `memory_limit`)

**Used in**: Step 2 - Processing GBIF parquet data

```yaml
processing:
  dask_workers: 4          # Number of Dask workers
  memory_limit: "8GB"      # Memory limit per Dask worker
```

**What it does:**
- Creates a Dask LocalCluster with specified workers
- Each worker handles partitions of the GBIF dataset
- Workers can use significant memory for large dataframes

**Memory considerations:**
- GBIF partitions can be large (100 MB - 1 GB each)
- Spatial joins require holding both GBIF points + wetland vectors in memory
- **Total memory used ≈ `dask_workers × memory_limit`**

**Recommendation:**
Calculate based on **total available RAM**:

**r6i.2xlarge (64 GB RAM):**
```yaml
dask_workers: 4
memory_limit: "12GB"  # 4 × 12 = 48 GB, leaves ~16 GB for OS/other
```

**r6i.4xlarge (128 GB RAM):**
```yaml
dask_workers: 8
memory_limit: "12GB"  # 8 × 12 = 96 GB, leaves ~32 GB for OS/other
```

**r6i.8xlarge (256 GB RAM):**
```yaml
dask_workers: 16
memory_limit: "12GB"  # 16 × 12 = 192 GB, leaves ~64 GB for OS/other
```

---

## Example Configurations

### Testing Configuration (Small Region)
```yaml
processing:
  parallel_workers: 4      # Lower for testing
  dask_workers: 2          # Conservative for memory
  memory_limit: "8GB"
  spatial_join:
    batch_size: 500000     # Standard batch size
```

### Production - r6i.2xlarge (8 vCPUs, 64 GB RAM)
```yaml
processing:
  parallel_workers: 8      # Match CPU count
  dask_workers: 4          # Conservative memory usage
  memory_limit: "12GB"     # 48 GB total
  spatial_join:
    batch_size: 1000000    # Larger batches for efficiency
```

### Production - r6i.4xlarge (16 vCPUs, 128 GB RAM)
```yaml
processing:
  parallel_workers: 16     # Match CPU count
  dask_workers: 8          # Use available memory
  memory_limit: "12GB"     # 96 GB total
  spatial_join:
    batch_size: 1000000
```

### Production - r6i.8xlarge (32 vCPUs, 256 GB RAM)
```yaml
processing:
  parallel_workers: 32     # Match CPU count
  dask_workers: 16         # Maximize parallelism
  memory_limit: "12GB"     # 192 GB total
  spatial_join:
    batch_size: 2000000    # Larger batches for speed
```

---

## Other Performance Parameters

### `chunk_size` (GBIF processing)
```yaml
gbif:
  chunk_size: 1000000  # Records per chunk
```

- Controls how many GBIF records to process before filtering
- **Higher** = fewer iterations, more memory
- **Lower** = more iterations, less memory
- Recommended: 500,000 - 2,000,000

### `batch_size` (Spatial joins)
```yaml
processing:
  spatial_join:
    batch_size: 500000  # GBIF points per spatial join batch
```

- Controls batch size for spatial joins with wetlands
- **Higher** = faster spatial joins, more memory
- **Lower** = slower but uses less memory
- Recommended: 500,000 - 2,000,000

### `checkpoint_interval`
```yaml
processing:
  checkpointing: true
  checkpoint_interval: 10  # Save every N chunks
```

- How often to save intermediate results to S3
- **Higher** = less S3 I/O, more risk if failure
- **Lower** = more S3 I/O, easier recovery
- Recommended: 10-20

---

## Performance Optimization Tips

### 1. **Maximize Vectorization Parallelism**
- Set `parallel_workers` = number of vCPUs
- Vectorization is CPU-bound, not memory-bound
- More workers = faster Step 1

### 2. **Balance Dask Workers vs Memory**
- Don't set `dask_workers × memory_limit` > 75% of total RAM
- Leave headroom for OS and other processes
- Monitor with `docker stats` or CloudWatch

### 3. **Use Larger Batches on Bigger Instances**
- Larger batches reduce overhead
- r6i.8xlarge can handle `batch_size: 2000000`
- r6i.2xlarge should use `batch_size: 500000`

### 4. **Monitor Memory Usage**
- Watch Docker logs for out-of-memory errors
- Check CloudWatch metrics for EC2 memory usage
- Reduce workers or batch sizes if OOM occurs

### 5. **Spatial Filtering is Key**
- The bounding box filter (automatic) is the biggest optimization
- For test runs, this reduces data by 90-99%
- For production, still significant (skips oceans, etc.)

---

## Troubleshooting

### Out of Memory Errors

**Symptoms:**
- Container killed unexpectedly
- "MemoryError" in logs
- EC2 instance becomes unresponsive

**Solutions:**
1. Reduce `dask_workers`
2. Reduce `memory_limit` per worker
3. Reduce `batch_size`
4. Reduce `chunk_size`
5. Scale up to larger EC2 instance

### Slow Processing

**Symptoms:**
- Step 1 taking > 4 hours (production)
- Step 2 taking > 24 hours (production)

**Solutions:**
1. Increase `parallel_workers` (if you have more CPUs)
2. Increase `dask_workers` (if you have more memory)
3. Increase `batch_size` (if you have memory headroom)
4. Scale up to larger EC2 instance
5. Check network speed to S3 (should be fast within same region)

### Worker Timeout Errors

**Symptoms:**
- Dask workers timing out
- "KilledWorker" errors

**Solutions:**
1. Reduce `memory_limit` (workers may be getting OOM killed)
2. Increase `timeout` settings in Dask (not currently exposed)
3. Reduce `batch_size` to process smaller chunks

---

## Monitoring Performance

### View Dask Dashboard

The pipeline logs the Dask dashboard URL:
```
Dask dashboard available at: http://127.0.0.1:8787/status
```

To access from your local machine, use SSH tunneling:
```bash
ssh -i your-key.pem -L 8787:localhost:8787 ec2-user@<instance-ip>
```

Then open `http://localhost:8787/status` in your browser.

### Check Docker Stats

```bash
# View real-time resource usage
docker stats gbif-pipeline
```

Shows:
- CPU usage
- Memory usage
- Network I/O
- Disk I/O

### Check CloudWatch

In AWS Console → CloudWatch → EC2 Metrics:
- CPUUtilization
- Memory Usage (if CloudWatch agent installed)
- NetworkIn/NetworkOut

---

## Summary

**TL;DR:**

1. **`parallel_workers`**: Set to number of CPU cores (vectorization)
2. **`dask_workers`**: Calculate based on available RAM (GBIF processing)
3. **`memory_limit`**: ~12 GB per worker is a good starting point
4. **Rule of thumb**: `dask_workers × memory_limit ≤ 75% of total RAM`
5. **Test first** with conservative settings, then increase if stable
