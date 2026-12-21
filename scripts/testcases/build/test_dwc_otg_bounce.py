#!/usr/bin/env python3
"""Check the dwc_otg bounce buffers for IN transfers.

The DWC OTG core of the Raspberry Pi only does DMA writes of whole words
and programs an IN transfer as a whole number of max packets, so an IN
transfer into a buffer whose length is not a multiple of 4 gets bytes
written past its end (OpenCCU/OpenCCU#4212). The kernel patch
0006-usb-dwc_otg-bounce-IN-transfers-at-the-DMA-mapping-b.patch bounces
such transfers in map_urb_for_dma/unmap_urb_for_dma hooks and copies the
data back after the unmap (OpenCCU/OpenCCU#4577).

The functions the patch adds are compiled from the patch itself, with
stubs of the USB core, and run against a simulated DMA engine that writes
whole words up to the next max packet. AddressSanitizer catches writes
past the bounce buffer; the stubs check that the copy back is done only
after the unmap and that every allocation is freed. Skipped without a C
compiler.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
PATCH = ROOT / ("buildroot-external/board/rpi5/patches/linux/"
                "0006-usb-dwc_otg-bounce-IN-transfers-at-the-DMA-mapping-b.patch")
CC = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc")

STUBS = r'''
#include <assert.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef uint32_t u32;
typedef unsigned int gfp_t;
#define ALIGN(x, a) (((x) + (a) - 1) & ~((__typeof__(x))(a) - 1))
#define PTR_ALIGN(p, a) ((__typeof__(p))ALIGN((uintptr_t)(p), (a)))
#define roundup(x, y) ((((x) + ((y) - 1)) / (y)) * (y))
#define min(a, b) ((a) < (b) ? (a) : (b))
#define max_t(t, a, b) ((t)(a) > (t)(b) ? (t)(a) : (t)(b))
#define URB_NO_TRANSFER_DMA_MAP 0x0004
#define URB_ALIGNED_TEMP_BUFFER 0x00800000
enum { PIPE_ISOC, PIPE_INTR, PIPE_CONTROL, PIPE_BULK };

struct usb_endpoint_descriptor { unsigned int maxp; };
struct usb_host_endpoint { struct usb_endpoint_descriptor desc; };
struct usb_iso_packet_descriptor { u32 offset, length, actual_length; };
struct usb_hcd { bool dma; struct { bool uses_pio_for_control; } self; };
struct urb {
    struct usb_host_endpoint *ep;
    int pipe;
    bool in;
    unsigned int transfer_flags;
    void *transfer_buffer, *sg;
    u32 transfer_buffer_length, actual_length;
    int num_sgs, number_of_packets;
    struct usb_iso_packet_descriptor iso_frame_desc[8];
};

static size_t cache_alignment = 64;
static int fail_alloc, fail_map;
static int allocations, maps, unmaps, failed_maps;
static bool mapped;             /* the device owns the mapped buffer */
static void *mapped_buffer;
static u32 mapped_length;

static int usb_endpoint_maxp(const struct usb_endpoint_descriptor *d) { return d->maxp; }
static bool usb_pipeisoc(int pipe) { return pipe == PIPE_ISOC; }
static bool usb_urb_dir_in(struct urb *u) { return u->in; }
static bool hcd_uses_dma(struct usb_hcd *h) { return h->dma; }
static size_t dma_get_cache_alignment(void) { return cache_alignment; }

static void *kmalloc(size_t n, gfp_t f)
{
    (void)f;
    if (fail_alloc)
        return NULL;
    allocations++;
    /* like kmalloc: aligned to 8 only, filled with garbage */
    unsigned char *p = malloc(n);
    assert(p && ((uintptr_t)p & 7) == 0);
    memset(p, 0xcc, n);
    return p;
}
static void kfree(void *p) { assert(!mapped); allocations--; free(p); }

static int usb_hcd_map_urb_for_dma(struct usb_hcd *h, struct urb *u, gfp_t f)
{
    (void)h; (void)f;
    if (fail_map) {
        failed_maps++;
        return -EAGAIN;
    }
    maps++;
    mapped = true;
    mapped_buffer = u->transfer_buffer;
    mapped_length = u->transfer_buffer_length;
    return 0;
}
static void usb_hcd_unmap_urb_for_dma(struct usb_hcd *h, struct urb *u)
{
    (void)h;
    assert(mapped);
    assert(u->transfer_buffer == mapped_buffer);
    assert(u->transfer_buffer_length == mapped_length);
    mapped = false;
    unmaps++;
}
/* the copy back must not happen while the device owns the buffer */
static void *checked_memcpy(void *d, const void *s, size_t n)
{
    assert(!mapped);
    return memcpy(d, s, n);
}
#define memcpy checked_memcpy
'''

TESTS = r'''
#undef memcpy
struct usb_hcd hcd = { .dma = true };

/* The core writes `count` words from `offset` of the mapped buffer. */
static void dma_write(u32 offset, u32 bytes, unsigned char value)
{
    assert(mapped);
    u32 words = (bytes + 3) / 4;
    assert(offset + words * 4 <= mapped_length);
    memset((unsigned char *)mapped_buffer + offset, value, words * 4);
}

static struct urb make_urb(int pipe, unsigned int maxp, unsigned char *buffer, u32 length)
{
    static struct usb_host_endpoint ep;
    ep.desc.maxp = maxp;
    struct urb u = { .ep = &ep, .pipe = pipe, .in = true,
                     .transfer_buffer = buffer, .transfer_buffer_length = length };
    return u;
}

/* A transfer of `length` bytes into a buffer at `misalign`, with a device
 * sending `sent` bytes; the core writes them up to the next max packet. */
static void transfer(int pipe, unsigned int maxp, u32 length, int misalign,
                     u32 sent, bool expect_bounce, u32 expect_mapped)
{
    unsigned char *mem = malloc(length + misalign + 16);
    unsigned char *buffer = mem + misalign;
    memset(mem, 0xa5, length + misalign + 16);
    struct urb u = make_urb(pipe, maxp, buffer, length);

    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0);
    assert(u.transfer_buffer_length == length);
    assert(((u.transfer_flags & URB_ALIGNED_TEMP_BUFFER) != 0) == expect_bounce);
    if (expect_bounce) {
        assert(u.transfer_buffer != buffer);
        assert(((uintptr_t)u.transfer_buffer % cache_alignment) == 0);
        assert(mapped_length == expect_mapped);
        /* the header is outside the mapped cache lines */
        assert((unsigned char *)dwc_otg_bounce_of(&u) + sizeof(struct dwc_otg_bounce)
               <= (unsigned char *)u.transfer_buffer);
        /* the core writes whole max packets */
        u32 written = sent ? roundup(sent, maxp) : 0;
        if (written > length)
            assert(written <= expect_mapped);
        dma_write(0, min(written, mapped_length), 0x5a);
    } else {
        assert(u.transfer_buffer == buffer);
        assert(mapped_length == length);
    }
    u.actual_length = min(sent, length);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    assert(!mapped && u.transfer_buffer == buffer);
    assert(!(u.transfer_flags & URB_ALIGNED_TEMP_BUFFER));
    assert(u.transfer_buffer_length == length);
    if (expect_bounce) {
        for (u32 i = 0; i < length + 16; i++)
            assert(buffer[i] == (i < u.actual_length ? 0x5a : 0xa5));
        for (int i = 0; i < misalign; i++)
            assert(mem[i] == 0xa5);
    }
    assert(allocations == 0);
    free(mem);
}

static void test_lengths(void)
{
    /* device descriptor: 18 bytes, endpoint 0 with 64 bytes; the device
     * sends 18 bytes, or (misbehaving) a full packet */
    transfer(PIPE_CONTROL, 64, 18, 0, 18, true, 64);
    transfer(PIPE_CONTROL, 64, 18, 0, 64, true, 64);
    transfer(PIPE_CONTROL, 8, 18, 0, 18, true, 24);
    /* config header, string descriptor */
    transfer(PIPE_CONTROL, 64, 9, 0, 9, true, 64);
    transfer(PIPE_CONTROL, 64, 255, 0, 34, true, 256);
    /* hub status bitmap, bulk-only CSW at high speed */
    transfer(PIPE_INTR, 1, 1, 0, 1, true, 4);
    transfer(PIPE_BULK, 512, 13, 0, 13, true, 512);
    /* short read */
    transfer(PIPE_CONTROL, 64, 255, 0, 0, true, 256);
    /* a whole number of words into an aligned buffer is not bounced */
    transfer(PIPE_CONTROL, 64, 8, 0, 8, false, 0);
    transfer(PIPE_BULK, 512, 18944, 0, 1514, false, 0);
    /* a buffer that is not word aligned is bounced */
    transfer(PIPE_BULK, 512, 64, 2, 64, true, 512);
    transfer(PIPE_CONTROL, 64, 18, 1, 18, true, 64);
}

static void test_not_bounced(void)
{
    unsigned char buffer[20];
    struct urb u;

    /* OUT */
    u = make_urb(PIPE_CONTROL, 64, buffer, 18);
    u.in = false;
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0 && u.transfer_buffer == buffer);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    /* pre-mapped, scatter-gather, without buffer, without DMA */
    u = make_urb(PIPE_BULK, 512, buffer, 13);
    u.transfer_flags = URB_NO_TRANSFER_DMA_MAP;
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0 && u.transfer_buffer == buffer);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    u = make_urb(PIPE_BULK, 512, buffer, 13);
    u.num_sgs = 1;
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0 && u.transfer_buffer == buffer);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    u = make_urb(PIPE_BULK, 512, NULL, 13);
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0 && u.transfer_buffer == NULL);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    struct usb_hcd pio = { .dma = false };
    u = make_urb(PIPE_CONTROL, 64, buffer, 18);
    assert(dwc_otg_map_urb_for_dma(&pio, &u, 0) == 0 && u.transfer_buffer == buffer);
    dwc_otg_unmap_urb_for_dma(&pio, &u);
    assert(allocations == 0);
}

static void test_failures(void)
{
    unsigned char buffer[20];
    struct urb u;
    int before = maps + failed_maps;

    /* the allocation fails: -ENOMEM to the submitter, nothing mapped */
    fail_alloc = 1;
    u = make_urb(PIPE_CONTROL, 64, buffer, 18);
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == -ENOMEM);
    assert(maps + failed_maps == before && u.transfer_buffer == buffer && !u.transfer_flags);
    fail_alloc = 0;

    /* the mapping fails: the URB is restored, the buffer freed */
    fail_map = 1;
    memset(buffer, 0xa5, sizeof(buffer));
    u = make_urb(PIPE_CONTROL, 64, buffer, 18);
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == -EAGAIN);
    assert(u.transfer_buffer == buffer && !u.transfer_flags && u.transfer_buffer_length == 18);
    for (unsigned int i = 0; i < sizeof(buffer); i++)
        assert(buffer[i] == 0xa5);
    assert(allocations == 0);
    fail_map = 0;
}

static void test_isochronous(void)
{
    /* three frames of a 1023-byte full-speed endpoint (odd lengths) */
    u32 offsets[] = { 0, 1023, 2046 }, lengths[] = { 1023, 1023, 1021 };
    u32 actual[] = { 1001, 0, 1021 }, length = 3067;
    unsigned char *buffer = malloc(length + 16);
    memset(buffer, 0xa5, length + 16);
    struct urb u = make_urb(PIPE_ISOC, 1023, buffer, length);
    u.number_of_packets = 3;
    for (int i = 0; i < 3; i++) {
        u.iso_frame_desc[i].offset = offsets[i];
        u.iso_frame_desc[i].length = lengths[i];
    }
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0);
    assert(u.transfer_flags & URB_ALIGNED_TEMP_BUFFER);
    /* the last frame may be written up to its max packet, as a word */
    assert(mapped_length == ALIGN(2046u + 1023u, 4u));
    for (int i = 0; i < 3; i++) {
        dma_write(offsets[i], roundup(lengths[i], 1023), 0x10 + i);
        u.iso_frame_desc[i].actual_length = actual[i];
    }
    /* (the frames written later overwrite the words written past the
     * end of the frames before) */
    for (int i = 0; i < 3; i++)
        memset((unsigned char *)u.transfer_buffer + offsets[i], 0x10 + i, lengths[i]);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
    assert(u.transfer_buffer == buffer && allocations == 0);
    for (int f = 0; f < 3; f++)
        for (u32 i = 0; i < lengths[f]; i++)
            assert(buffer[offsets[f] + i] == (i < actual[f] ? 0x10 + f : 0xa5));
    for (u32 i = length; i < length + 16; i++)
        assert(buffer[i] == 0xa5);
    free(buffer);

    /* frames of whole words into an aligned buffer are not bounced */
    unsigned char aligned[64] __attribute__((aligned(8)));
    u = make_urb(PIPE_ISOC, 16, aligned, 64);
    u.number_of_packets = 2;
    u.iso_frame_desc[0] = (struct usb_iso_packet_descriptor){ 0, 32, 0 };
    u.iso_frame_desc[1] = (struct usb_iso_packet_descriptor){ 32, 32, 0 };
    assert(dwc_otg_map_urb_for_dma(&hcd, &u, 0) == 0 && u.transfer_buffer == aligned);
    dwc_otg_unmap_urb_for_dma(&hcd, &u);
}

int main(void)
{
    for (size_t align = 32; align <= 128; align *= 2) {
        cache_alignment = align;
        test_lengths();
        test_not_bounced();
        test_failures();
        test_isochronous();
    }
    /* every mapping was unmapped (one failed mapping per round) */
    assert(maps == unmaps && failed_maps == 3);
    puts("ok");
    return 0;
}
'''


def patch_code():
    """The C code the patch adds to dwc_otg_hcd_linux.c for the bounce
    buffers (from its definitions up to the end of the unmap hook)."""
    added = [line[1:] for line in PATCH.read_text().splitlines()
             if line.startswith("+") and not line.startswith("+++")]
    text = "\n".join(added)
    start = text.index("#define DWC_OTG_DMA_ALIGN")
    unmap = text.index("static void dwc_otg_unmap_urb_for_dma(", start)
    end = text.index("\n}\n", unmap) + 3
    return text[start:end]


@unittest.skipUnless(CC, "no C compiler")
class DwcOtgBounceTest(unittest.TestCase):
    def test_hooks_are_installed(self):
        text = PATCH.read_text()
        self.assertIn("+\t.map_urb_for_dma = dwc_otg_map_urb_for_dma,", text)
        self.assertIn("+\t.unmap_urb_for_dma = dwc_otg_unmap_urb_for_dma,", text)
        # the align buffer of assign_and_init_hc() is not used for it
        self.assertNotIn("dwc_otg_hcd.c", text)

    def test_simulated_transfers(self):
        code = patch_code()
        self.assertTrue(re.search(r"static int dwc_otg_map_urb_for_dma\(", code))
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "bounce.c")
            source.write_text(STUBS + code + TESTS)
            binary = Path(tmp, "bounce")
            flags = ["-std=gnu11", "-g", "-O1", "-Wall", "-Wextra", "-Werror",
                     "-Wno-unused-parameter", "-Wno-sign-compare"]
            sanitize = ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
            result = subprocess.run([CC, *flags, *sanitize, "-o", str(binary), str(source)],
                                    capture_output=True, text=True)
            if result.returncode:
                # (without sanitizer runtime)
                result = subprocess.run([CC, *flags, "-o", str(binary), str(source)],
                                        capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(run.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
