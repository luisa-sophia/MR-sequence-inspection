from __future__ import annotations
from typing import Optional, Any
from functools import lru_cache
from heudiconv.utils import SeqInfo
import heudiconv.bids as _hb
import logging
import json
import os
import pandas as pd
import re
import numpy as np
import fnmatch
import glob

lgr = logging.getLogger("heudiconv")


# This script provides the heuristic to use heudiconv on the STAD dataset.
# More specifically, it defines which DICOM folders are converted to nifti, and how they are named. 
# Heudiconv will also put the files in a BIDS-conform folder structure (https://bids.neuroimaging.io/getting_started/folders_and_files/folders.html).
# Rules are adapted for the STAD dataset, where we e.g. know that each subject has only one of each structural scan, and potentially several fMRI scans with differing tasks.
# AUTHOR: Luisa Seckinger
# Last update: 20.11.26

# ------------------------------------------------------------
# Populate IntendedFor options (sbref image, important for fMRI prep)
# ------------------------------------------------------------
POPULATE_INTENDED_FOR_OPTS = {
    "matching_parameters": ["ImagingVolume", "Shims"],
    "criterion": "Closest",
}

# sessions listed in this file (columns: id, matching_parameters) use other matching parameters
FMAP_MATCH_PATH = os.environ.get("HEUDICONV_FMAP_MATCH_FILE", "")
FMAP_MATCH = {}
if FMAP_MATCH_PATH:
    _t = pd.read_csv(FMAP_MATCH_PATH, sep="\t", dtype=str)
    FMAP_MATCH = {i: p.split(",") for i, p in zip(_t["id"], _t["matching_parameters"])}

# values that never match any fieldmap
_NO_MATCH = {
    "Shims": [[float("nan")] * 8],
    "ImagingVolume": [np.full((4, 4), np.nan), (0, 0, 0)],
}

_orig_key_info = _hb.get_key_info_for_fmap_assignment
_orig_find_fmaps = _hb.find_compatible_fmaps_for_session


#load once
@lru_cache(maxsize=None)
def _bidsignore_patterns(folder):
    """Patterns of the first .bidsignore found in folder or above."""
    while not os.path.isfile(os.path.join(folder, ".bidsignore")):
        if folder == os.path.dirname(folder):
            return ()
        folder = os.path.dirname(folder)
    with open(os.path.join(folder, ".bidsignore")) as f:
        lines = [line.strip() for line in f]
    return tuple(p.strip("/") for p in lines if p and not p.startswith(("#", "!")))


def _is_bidsignored(path):
    path = os.path.abspath(path)
    return any(
        fnmatch.fnmatch(path, "*/" + pat) or fnmatch.fnmatch(path, "*/" + pat + "/*")
        for pat in _bidsignore_patterns(os.path.dirname(path))
    )


def _load_shims(json_file):
    with open(json_file) as f:
        return json.load(f).get("ShimSetting")

#some mp2rage images did not have a shim field which made the pipeline crash
#this is a workaround to temporarily set the function that retrieves the metadata
#to a replacement that does not raise an error but accepts a missing Shim field
def _tolerant_key_info(json_file, param):
    """Bidsignored files and files without ShimSetting match no fieldmap instead of crashing."""
    if param in _NO_MATCH and _is_bidsignored(json_file):
        return _NO_MATCH[param]
    if param == "Shims" and _load_shims(json_file) is None:
        lgr.warning('%s has no "ShimSetting", so no fieldmap is assigned to it.', json_file)
        return _NO_MATCH["Shims"]
    if param == "ImagingVolume" and len(glob.glob(json_file[:-5] + ".nii*")) != 1:
        raise RuntimeError(f"Expected exactly one NIfTI next to {json_file}: remove it or add it to .bidsignore.")
    return _orig_key_info(json_file, param)

#control whether heudiconv fails:
# - allow different fieldmap matching setting for single sessions through env
# - dont raise error if some images have no shim setting 
# - raise error if any bold run does not have fieldmap match
def _find_fmaps_checked(session, matching_parameters=None, *args, **kwargs):
    """Apply per-session overrides, warn on shim mismatch, fail if a bold run has no fieldmap."""
    parts = os.path.normpath(session).split(os.sep)[-2:]
    session_id = "_".join(p for p in parts if p.startswith(("sub-", "ses-")))
    if session_id in FMAP_MATCH:
        lgr.warning("%s: matching fieldmaps on %s (from %s).", session_id, FMAP_MATCH[session_id], FMAP_MATCH_PATH)
        matching_parameters = FMAP_MATCH[session_id]
    if matching_parameters is not None:
        kwargs["matching_parameters"] = matching_parameters

    compatible = _orig_find_fmaps(session, *args, **kwargs)
    has_fmap = {os.path.abspath(j) for j, fmaps in (compatible or {}).items() if fmaps}
    fmap_shims = [_load_shims(j) for j in glob.glob(os.path.join(session, "fmap", "*.json"))]

    no_fmap = []
    for j in sorted(glob.glob(os.path.join(session, "func", "*_bold.json"))):
        if _is_bidsignored(j):
            continue
        if _load_shims(j) not in fmap_shims:
            lgr.warning("SHIM MISMATCH: %s has %s, fieldmaps have %s.", os.path.basename(j), _load_shims(j), fmap_shims)
        if os.path.abspath(j) not in has_fmap:
            no_fmap.append(os.path.basename(j))
    if no_fmap:
        raise RuntimeError(
            f"No compatible fieldmap for {no_fmap} in {session}. To assign one anyway, "
            "add this session to the HEUDICONV_FMAP_MATCH_FILE file."
        )
    return compatible


_hb.get_key_info_for_fmap_assignment = _tolerant_key_info
_hb.find_compatible_fmaps_for_session = _find_fmaps_checked
# ------------------------------------------------------------
# Load subject-specific fMRI task map from external file
# ------------------------------------------------------------
# was the subject scanned in the SOC or NSOC condition?
TASKMAP_PATH = os.environ.get("HEUDICONV_TASKMAP", "")

try:
    task_map_tsv = pd.read_csv(TASKMAP_PATH, sep = "\t", dtype = str)
    TASK_MAP = dict(zip(task_map_tsv["PatientID"], task_map_tsv["fMRI_Condition"]))
except Exception as e:
    lgr.warning(f"Could not load task map from path '%s' (must be a tab-separated file with 'Scan' and 'fMRI_Condition' columns, passed in via the HEUDICONV_TASKMAP environment variable"\
                "Error: %s", TASKMAP_PATH, e, exc_info=True)
    TASK_MAP = {}



def create_key(template, outtype=("nii.gz",), annotation_classes=None):
    if not template:
        raise ValueError("Template must be a valid format string")
    return (template, outtype, annotation_classes)

# ------------------------------------------------------------
# Main heuristic
# ------------------------------------------------------------
def infotodict(seqinfo: list[SeqInfo]):

    # NOTES
    # - The output Dataset is NOT YET BIDS conform. MP2RAGE needs to be denoised and UNI images moved to derivatives after
    # ------------------------------------------------------------
    # BIDS keys
    # ------------------------------------------------------------

    #=== IMAGE TYPES =====================================
    #MP2RAGE inv times
    #we know each subject has only one T1w set, thus no run idx (otherwise add run-{subindex:02d})
    mp2rage = create_key("sub-{subject}/{session}/anat/sub-{subject}_{session}_inv-{inv}_MP2RAGE") 

    #MP2RAGE UNI image (t1)
    #we know each subject has only one T1w set, thus no run idx (otherwise add run-{item:02d})
    unit1 = create_key("sub-{subject}/{session}/anat/sub-{subject}_{session}_UNIT1")
    #we'll later use the inv times to denoise UNIT1, the denoised image is later put in derivatives (call it desc-denoised_UNIT1.nii.gz or desc-denoised_T1w.nii.gz)


    #set up functional, we have also a direction (anterior posterior and vice versa)
    func = create_key("sub-{subject}/{session}/func/sub-{subject}_{session}_task-{task}_dir-{dir}_run-{item:02d}_bold")
    #field map, to be used for susceptibility distortion correction (no task label according to BIDS)
    fmap_func = create_key("sub-{subject}/{session}/fmap/sub-{subject}_{session}_dir-{dir}_run-{item:02d}_epi")


    info = {
        mp2rage: [], 
        unit1: [], 
        func: [], 
        fmap_func: [],
        }


    inv = 0

    patient_id = seqinfo[0].patient_id

    task_label = TASK_MAP.get(patient_id, "unknown")  # fallback if not in the map
    lgr.info(f"Determined fMRI Task via Scanner PatientID '{patient_id}': '{task_label}'")
    skipped = []

    for s in seqinfo:
            desc = s.series_description
            #we only care about primary images, i.e. nothing that is created after patient examination
            if 'PRIMARY' in s.image_type:
                #=== /ANAT =============================================================
                if("t1" in desc.lower()):
                    #if an image is a readout between the two inversion pulses (INV)
                    INV = re.search(r"INV(\d)", desc) 
                    if INV:
                        inv = INV.group(1)
                        info[mp2rage].append({"item": s.series_id, "inv" : inv})
    
                    #if an image is an UNI image which is derived from the two GRE INV images
                    # (note that we will have to denoise the background later, which is why we keep the INV images)
                    elif("UNI_Images" in s.series_description):
                        info[unit1].append({"item": s.series_id})
    
    
                #=== /FUNC ===================================================
                #bold
                elif("ep2d_bold" in s.series_description):
                    #direction comes after 1p25 in series_description
                    direction =  s.series_description.split("p3s2_")[1].split("_")[0].lower()
                    #main bold run
                    if(direction == 'ap'):
                        info[func].append({"item": s.series_id, "task": task_label, "dir" : direction})
                    #fmap reverse encoding direction
                    elif(direction == "pa"):
                        info[fmap_func].append({"item": s.series_id, "dir" : direction})

                #=== SKIP & ignore =====================================================
                else:
                    skipped.append(s.series_description)
            else:
                #secondary images
                skipped.append(s.series_description)
        

    if skipped:
        lgr.warning(
            "Excluded the following %d of %d sequences from conversion, based on specified heuristic:\n%s"
            % (len(skipped), len(seqinfo), "\n".join(skipped))
        )

    return info
