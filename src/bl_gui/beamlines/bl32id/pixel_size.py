"""TXM effective pixel size at the sample plane (32-ID).

Same formula as the TXM optics calculator launched from pystream
(txm_calc/optics_calc.py, calculate(); txm_calc/pixel_size.py):

    λ [nm]      = hc / E                      hc = 1239.84198 eV·nm
    f [mm]      = D_zp[µm] · Δr_n[nm] / λ / 1000   (nominal Δr_n)
    M_zp        = camera_distance[mm] / f
    M_tot       = M_zp · M_objective
    pixel [nm]  = camera_pixel[µm] · binning · 1000 / M_tot

32id:TXMOptics:ImagePixelSize is stored in MICRONS: that is the
record's EGU, the unit the HDF attribute (TomoScanDetectorAttributes.xml,
"Pixel size on sample (microns)") documents, and what reconstruction
reads. effective_pixel_nm() returns nm; write effective_pixel_um().
"""

HC_EV_NM = 1239.84198

# Fixed optics (30 nm zone plate, 9X objective, Oryx ORX-10G-310S9M).
ZP_DRN_NM = 30.0
ZP_DIAMETER_UM = 300.0
OBJECTIVE_MAG = 9.0
CAMERA_PIXEL_UM = 3.45

# Live inputs / output.
ENERGY_PV = "32ida:BraggERdbkAO"          # keV
BINNING_PV = "32idbSP1:cam1:BinX_RBV"
DISTANCE_PV = "32idbSoft:m1.RBV"          # Det Z, mm (ZP-to-detector distance)
PIXEL_SIZE_PV = "32id:TXMOptics:ImagePixelSize"   # microns


def effective_pixel_nm(energy_keV, binning, camera_distance_mm,
                       drn_nm=ZP_DRN_NM, zp_diameter_um=ZP_DIAMETER_UM,
                       objective_mag=OBJECTIVE_MAG,
                       camera_pixel_um=CAMERA_PIXEL_UM):
    """Effective pixel size [nm], or None for non-physical inputs."""
    try:
        e_eV = float(energy_keV) * 1000.0
        binning = float(binning)
        dist = float(camera_distance_mm)
    except (TypeError, ValueError):
        return None
    if e_eV <= 0 or binning <= 0 or dist <= 0:
        return None
    wavelength_nm = HC_EV_NM / e_eV
    focal_mm = zp_diameter_um * drn_nm / wavelength_nm / 1000.0
    total_mag = (dist / focal_mm) * objective_mag
    return camera_pixel_um * binning * 1000.0 / total_mag


def effective_pixel_um(energy_keV, binning, camera_distance_mm, **kw):
    """Effective pixel size [µm] — the unit ImagePixelSize is stored in."""
    nm = effective_pixel_nm(energy_keV, binning, camera_distance_mm, **kw)
    return None if nm is None else nm / 1000.0
