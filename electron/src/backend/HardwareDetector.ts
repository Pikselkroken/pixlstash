import { execFile } from 'node:child_process';
import { readdir, readFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import { Accel, ACCEL_LABELS, isRetired, ROCM_LIBRARIES, rocmLibraryDir } from '../config';

const execFileP = promisify(execFile);

export interface Hardware {
  os: 'win' | 'mac' | 'linux';
  arch: 'x64' | 'arm64';
  /** Accelerators available on this machine, best-first. Always ends with 'cpu'. */
  accelerators: Accel[];
  /** GPU name when detected, for display. */
  gpuName?: string;
}

function currentOs(): Hardware['os'] {
  if (process.platform === 'win32') return 'win';
  if (process.platform === 'darwin') return 'mac';
  return 'linux';
}

function currentArch(): Hardware['arch'] {
  return process.arch === 'arm64' ? 'arm64' : 'x64';
}

/**
 * The oldest driver branch that runs CUDA 13 (580, both Linux and Windows).
 * The cu132 overlay's onnxruntime-gpu is a CUDA 13 build, and it carries its
 * own CUDA 13 runtime, cuBLAS, cuDNN and other libraries as NVIDIA's pip
 * wheels. Those run on any CUDA 13 driver through minor-version compatibility;
 * below 580 they cannot initialise CUDA at all, so the overlay would be a
 * multi-GB download that runs on the CPU.
 */
export const MIN_CUDA13_DRIVER = 580;

/**
 * True unless `driverVersion` ("615.71.09", "581.57") is a branch older than
 * {@link MIN_CUDA13_DRIVER}. An unreadable version answers true: the install
 * still works and the backend falls back to CPU on its own, so a parse miss
 * must not hide the GPU.
 */
export function driverRunsCuda13(driverVersion: string | undefined): boolean {
  const major = Number.parseInt(driverVersion ?? '', 10);
  return Number.isNaN(major) || major >= MIN_CUDA13_DRIVER;
}

/**
 * The oldest compute capability the cu132 overlay's onnxruntime-gpu has GPU code
 * for (GTX 16, RTX 20). Drivers 580 to 582 still run the older cards, but every
 * model would fail on one.
 */
export const MIN_CUDA13_CAPABILITY = 7.5;

/**
 * The least total memory a card needs, the backend's own limit. A card sold with
 * 3 GB can report a little less than 3072. Below the limit the backend runs the
 * models on the CPU.
 */
export const MIN_CUDA13_MEMORY_MIB = 3000;

/**
 * The least total memory JoyCaption needs, for a card sold with 8 GB. Its small
 * size takes about 6 GB, the most Settings allows PixlStash there. On a smaller
 * card its task would wait for ever.
 */
const MIN_JOYCAPTION_MEMORY_MIB = 7500;

/** nvidia-smi's one line per GPU ("6.1, 8192 MiB"). A value it cannot read is NaN. */
function parseCards(cards: string): { capability: number; memory: number }[] {
  return cards
    .split('\n')
    .filter((l) => l.trim().length > 0)
    .map((line) => {
      const [capability, memory] = line.split(',').map((field) => Number.parseFloat(field));
      return { capability, memory };
    });
}

/**
 * True unless every card in `cards` (see {@link parseCards}) is older than {@link MIN_CUDA13_CAPABILITY} or smaller than
 * {@link MIN_CUDA13_MEMORY_MIB}. As with the driver, a value that cannot be read
 * must not hide the GPU.
 */
export function anyCardRunsCuda13(cards: string): boolean {
  const parsed = parseCards(cards);
  return (
    parsed.length === 0 ||
    parsed.some((c) => !(c.capability < MIN_CUDA13_CAPABILITY) && !(c.memory < MIN_CUDA13_MEMORY_MIB))
  );
}

/** Its own query: an nvidia-smi that does not know the field fails the whole call. */
async function nvidiaCards(): Promise<string> {
  try {
    const args = ['--query-gpu=compute_cap,memory.total', '--format=csv,noheader'];
    return (await execFileP('nvidia-smi', args, { timeout: 4000 })).stdout;
  } catch (e) {
    console.warn('[hardware] could not read the GPU compute capability and memory:', e);
    return '';
  }
}

async function nvidiaGpu(): Promise<{ name: string; driver?: string } | null> {
  try {
    const { stdout } = await execFileP(
      'nvidia-smi',
      ['--query-gpu=name,driver_version', '--format=csv,noheader'],
      { timeout: 4000 },
    );
    const line = stdout.split('\n').find((l) => l.trim().length > 0);
    if (!line) return { name: 'NVIDIA GPU' };
    // "NVIDIA GeForce RTX 5090, 615.71.09": the first GPU's model and driver.
    const comma = line.lastIndexOf(',');
    if (comma < 0) return { name: line.trim() || 'NVIDIA GPU' };
    return { name: line.slice(0, comma).trim() || 'NVIDIA GPU', driver: line.slice(comma + 1).trim() };
  } catch {
    return null;
  }
}

/** PCI vendor ID for AMD/ATI, as written in each /sys/bus/pci/devices entry. */
const AMD_PCI_VENDOR = '0x1002';

/**
 * Cheap, Linux-only sysfs probe for an AMD GPU when `rocminfo` isn't installed.
 * Reads the PCI vendor ID of each device and looks for AMD (0x1002) on a display/
 * VGA-class device. This is a few small synchronous-ish file reads under
 * /sys/bus/pci/devices, no process spawn, so it's safe to run on the boot path.
 */
async function hasAmdPciDevice(): Promise<boolean> {
  try {
    const devices = await readdir('/sys/bus/pci/devices');
    for (const dev of devices) {
      const base = `/sys/bus/pci/devices/${dev}`;
      let vendor: string;
      try {
        vendor = (await readFile(`${base}/vendor`, 'utf8')).trim().toLowerCase();
      } catch {
        continue; // device disappeared / unreadable; skip it
      }
      if (vendor !== AMD_PCI_VENDOR) continue;
      // PCI class 0x03xxxx == display controller (VGA/3D). Restrict to GPUs so a
      // non-GPU AMD device (chipset, audio) doesn't get mistaken for a GPU.
      try {
        const cls = (await readFile(`${base}/class`, 'utf8')).trim().toLowerCase();
        if (cls.startsWith('0x03')) return true;
      } catch {
        // No class file but vendor is AMD - treat as a candidate GPU.
        return true;
      }
    }
  } catch (e) {
    // /sys not present (non-Linux, container) - not an error worth surfacing.
    console.warn('[hardware] could not scan /sys/bus/pci/devices for an AMD GPU:', e);
  }
  return false;
}

async function hasAmdRocmGpu(): Promise<string | null> {
  // ROCm is Linux-only for our bundles. Probe rocminfo first; if it isn't
  // installed, fall back to the /sys PCI vendor ID (0x1002 = AMD).
  if (currentOs() !== 'linux') return null;
  try {
    const { stdout } = await execFileP('rocminfo', [], { timeout: 4000 });
    if (/gfx\d+/i.test(stdout)) return 'AMD GPU (ROCm)';
  } catch {
    /* rocminfo not installed - fall through to the sysfs vendor probe */
  }
  if (await hasAmdPciDevice()) return 'AMD GPU (ROCm)';
  return null;
}

/**
 * Detect the OS/arch and which compute accelerators this machine can use, in
 * priority order. The LM Studio model: we recommend the first accelerator for
 * which a catalog bundle exists, but always offer CPU as a universal fallback.
 *
 * `forcedAccel` (from the `--force-backend=` flag / `PIXLSTASH_FORCE_BACKEND`
 * env var, parsed and validated by {@link parseForcedBackend}) fakes the GPU
 * probe so the download/overlay flow can be tested without the matching GPU. It
 * is injected into `accelerators` ahead of CPU (deduped, real probes still run
 * and keep their priority), and sets a synthetic `gpuName`. It never influences
 * the install index or package - the overlay still resolves through the
 * hardcoded ONNX_PACKAGE and ORT_GPU_PIN maps keyed by this validated `Accel`.
 *
 * `rocmLibs` and `amdGpu` are the ROCm library and AMD GPU probes; tests pass
 * their own.
 */
export async function detectHardware(
  forcedAccel: Accel | null = null,
  rocmLibs: () => string | null = rocmLibraryDir,
  amdGpu: () => Promise<string | null> = hasAmdRocmGpu,
): Promise<Hardware> {
  const os = currentOs();
  const arch = currentArch();
  const accelerators: Accel[] = [];
  let gpuName: string | undefined;

  // Apple Silicon → Metal, which the bundled macOS runtime already covers.
  if (os === 'mac' && arch === 'arm64') {
    accelerators.push('metal');
  }

  const nvidia = await nvidiaGpu();
  if (nvidia && os !== 'mac') {
    const cards = driverRunsCuda13(nvidia.driver) ? await nvidiaCards() : '';
    if (!anyCardRunsCuda13(cards)) {
      // Listed as the retired cu128, which is never offered, so that JoyCaption
      // still gets the GPU (see backendDevice). Without it JoyCaption runs on the CPU.
      if (parseCards(cards).some((c) => !(c.memory < MIN_JOYCAPTION_MEMORY_MIB))) accelerators.push('cu128');
      gpuName = nvidia.name;
      console.warn(
        `[hardware] ${nvidia.name}: GPU acceleration needs one card with at least compute ` +
          `capability ${MIN_CUDA13_CAPABILITY} and ${MIN_CUDA13_MEMORY_MIB} MiB of memory, so it is not offered. ` +
          `nvidia-smi reports: ${cards.trim().split(/\s*\n/).join('; ')}`,
      );
    } else if (driverRunsCuda13(nvidia.driver)) {
      accelerators.push('cu132');
      gpuName = nvidia.name;
    } else {
      // Not offered: the CUDA 13 libraries would install and then never see
      // the GPU. An existing CUDA 12.8 overlay keeps working (see RETIRED_ACCELS).
      console.warn(
        `[hardware] ${nvidia.name} has driver ${nvidia.driver}; GPU acceleration needs ` +
          `driver ${MIN_CUDA13_DRIVER} or newer (CUDA 13), so it is not offered`,
      );
    }
  }

  // An AMD GPU is offered the migraphx overlay when ROCm 7 with MIGraphX is
  // installed: the overlay holds only ONNX Runtime, which links ROCm's own
  // libraries. rocm itself is retired (see RETIRED_ACCELS) and never offered;
  // it is listed so the AMD GPU is named, and so a forced rocm is deduped.
  const rocm = await amdGpu();
  if (rocm) {
    if (arch !== 'x64') {
      console.warn(`[hardware] ${rocm}: onnxruntime-migraphx is built for x86-64 only, so it is not offered`);
    } else if (rocmLibs() === null) {
      console.warn(
        `[hardware] ${rocm}: GPU acceleration needs ROCm 7 with MIGraphX (${ROCM_LIBRARIES.join(', ')} ` +
          'under $ROCM_PATH/lib or /opt/rocm/lib), so it is not offered',
      );
    } else {
      accelerators.push('migraphx');
    }
    accelerators.push('rocm');
    gpuName = gpuName ?? rocm;
  }

  // Inject the forced accelerator (if any) as available, keeping the existing
  // priority ordering: real probes above keep their slot; the forced one is
  // added only if not already detected, just ahead of the CPU fallback. 'cpu'
  // is always present below, so forcing 'cpu' is a no-op on the list.
  if (forcedAccel && forcedAccel !== 'cpu' && !accelerators.includes(forcedAccel)) {
    accelerators.push(forcedAccel);
    gpuName = gpuName ?? `${ACCEL_LABELS[forcedAccel]} [forced]`;
  }

  accelerators.push('cpu');
  return { os, arch, accelerators, gpuName };
}

/**
 * GPU accelerators worth offering on top of the bundled env. The installer
 * already ships a working `bundledAccel` (cpu on Windows/Linux, metal on macOS);
 * this returns the detected discrete-GPU accelerators (cu132, migraphx) that need an
 * on-demand wheel overlay. Empty when the bundled env already covers the GPU
 * (e.g. Metal on Apple Silicon). A retired accelerator (cu128, rocm) is never
 * offered: its install is refused (forcing one with --force-backend offers
 * nothing).
 */
export function gpuUpgrades(hw: Hardware, bundledAccel: Accel): Accel[] {
  return hw.accelerators.filter((a) => a !== 'cpu' && a !== bundledAccel && !isRetired(a));
}
