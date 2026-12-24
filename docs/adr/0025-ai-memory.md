# 0025. AI batches that fit in memory

- Status: Accepted
- Date: 2026-12-24

## Context
A model was given 16 photos at once. In a container limited to 2.6 GB, captioning 11 photos got
the worker killed. Linux does this without an error the program could catch, so the job also
stayed "running" for good and its photos were never analysed.

Measured on a CPU with synthetic 1024 px photos (resident memory, torch 2.15):

| Model | Kept once it has run | For 1 photo | For 4 | For 16 |
|---|---|---|---|---|
| SigLIP 2 (embed) | 990 MB | +0 | +35 MB | +120 MB |
| RT-DETR (detect) | 480 MB | +110 MB | +440 MB | +1.6 GB |
| Florence-2 (caption) | 880 MB | +190 MB | +870 MB | not run, about 4 GB expected |

Captions were cut short for the measurement; full ones need somewhat more, so we count 300 MB
per photo. Bigger batches are faster per photo, so always using 1 would waste large machines.

## Decision
- **Ask before each batch.** Free memory is the smaller of what Linux reports and what the
  container's limit leaves. Minus a reserve and the model's first-run cost, divided by its cost
  per photo, gives the size: at least 1, at most `analysis.batch_size` (still 16). The figures
  live in `analysis/memory.py`. A model without figures, or a system that does not report its
  memory, gets the full batch as before.
- **When memory runs out and the error can be caught** (GPU, numpy, some CPU cases), try again
  with half as many photos and keep that limit until the worker restarts.
- **When the worker was killed**, it puts back the jobs it left when it starts again, and a job
  on its second attempt uses a quarter of the batch. After `max_attempts` the job is marked dead
  with the likely reason.
- `pixelarchive doctor` compares the memory in all with what the chosen models need.

Checked with the real models one after another in one process limited to 2.6 GB without swap:
embed took 16 photos at once, detect 12 then 4, captions (full length) 2 and 2. The peak was
2.2 GB and nothing was killed.

## Consequences
- With the default modules a worker needs about 2.5 GB. Below that it can still be killed: it
  keeps every model loaded. Unloading idle models is a possible next step.
- Figures are for the default models. A larger model set with `embed_model` needs more than
  we count; the retry is the safety net.
- Jobs are recovered by the machine that ran them. If a container is replaced rather than
  restarted while a job runs, its name changes and the job is not recovered.
