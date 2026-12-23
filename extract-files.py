#!/usr/bin/env -S PYTHONPATH=../../../tools/extract-utils python3
#
# SPDX-FileCopyrightText: The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from extract_utils.fixups_blob import (
    blob_fixup,
    blob_fixups_user_type,
)
from extract_utils.fixups_lib import (
    lib_fixups,
    lib_fixups_user_type,
)
from extract_utils.main import (
    ExtractUtils,
    ExtractUtilsModule,
)

namespace_imports = [
    'device/oneplus/sm8750-common',
    'hardware/qcom-caf/sm8750',
    'hardware/qcom-caf/wlan',
    'hardware/oplus',
    'vendor/qcom/opensource/commonsys/display',
    'vendor/qcom/opensource/commonsys-intf/display',
    'vendor/qcom/opensource/dataservices',
]


def lib_fixup_vendor_suffix(lib: str, partition: str, *args, **kwargs):
    return f'{lib}_{partition}' if partition == 'vendor' else None


def lib_fixup_system_suffix(lib: str, partition: str, *args, **kwargs):
    return f'{lib}_system' if partition in ['system', 'system_ext', 'product'] else None


def lib_fixup_compat_suffix(lib: str, *args, **kwargs):
    return f'{lib}_compat'


lib_fixups: lib_fixups_user_type = {
    **lib_fixups,
    (
        'vendor.oplus.hardware.subsys_radio-V2-ndk',
    ): lib_fixup_compat_suffix,
    (
        'com.qualcomm.qti.dpm.api@1.0',
        'vendor.qti.ImsRtpService-V1-ndk',
        'vendor.qti.diaghal-V1-ndk',
        'vendor.qti.hardware.dpmaidlservice-V1-ndk',
        'vendor.qti.hardware.wifidisplaysession_aidl-V1-ndk',
        'vendor.qti.qccsyshal_aidl-V1-ndk',
        'vendor.qti.qccvndhal_aidl-V1-ndk',
    ): lib_fixup_vendor_suffix,
    (
        'libaudiofoundation',
    ): lib_fixup_system_suffix,
}

def fixup_dolby_vision_codecs(ctx, file, file_path, *args, **kwargs):
    """Enable only the three DV codecs and validate the complete result before writing."""
    path = Path(file_path)
    original = path.read_text()
    targets = {
        'c2.qti.dv.encoder',
        'c2.qti.dv.decoder',
        'c2.qti.dv.decoder.secure',
    }
    profiles = ('256-8', '256-256', '256-1024')
    codec_pattern = r'<MediaCodec\b[^>]*>.*?</MediaCodec>'

    # COS keeps DV codecs in the separately included media_codecs_dolby_vision.xml.
    # Preserve that layout; require all targets only when inline DV is present.
    inline_names = set(re.findall(r'<MediaCodec\b[^>]*\bname="([^"]+)"', original))
    if not targets.intersection(inline_names):
        ET.fromstring(original)
        return

    def is_target(block):
        codec = ET.fromstring(block)
        return (codec.get('name') in targets
                and codec.get('type') == 'video/dolby-vision')

    def uncomment(match):
        content = match.group(1)
        blocks = re.findall(codec_pattern, content, re.DOTALL)
        if not any(is_target(block) for block in blocks):
            return match.group(0)
        if (not all(is_target(block) for block in blocks)
                or re.sub(codec_pattern, '', content, flags=re.DOTALL).strip()):
            raise ValueError('Refusing to enable a mixed Dolby Vision comment block')
        return content

    result = re.sub(r'<!--(.*?)-->', uncomment, original, flags=re.DOTALL)

    def add_profiles(match):
        block = match.group(0)
        if not is_target(block):
            return block
        codec = ET.fromstring(block)
        present = [feature.get('value') for feature in codec.findall('Feature')
                   if feature.get('name') == 'profile-and-level']
        additions = ''.join(
            f'            <Feature name="profile-and-level" value="{profile}" />\n'
            for profile in profiles if profile not in present)
        if not additions:
            return block
        return block.replace('</MediaCodec>', additions + '        </MediaCodec>')

    # Ignore unrelated comments while adding profiles to active codecs.
    result = re.sub(r'<!--.*?-->|' + codec_pattern,
                    lambda match: match.group(0) if match.group(0).startswith('<!--')
                    else add_profiles(match), result, flags=re.DOTALL)
    before = ET.fromstring(original)
    after = ET.fromstring(result)
    for name in targets:
        codecs = [codec for codec in after.iter('MediaCodec') if codec.get('name') == name]
        if len(codecs) != 1 or codecs[0].get('type') != 'video/dolby-vision':
            raise ValueError(f'Expected one Dolby Vision codec: {name}')
        present = [feature.get('value') for feature in codecs[0].findall('Feature')
                   if feature.get('name') == 'profile-and-level']
        if any(present.count(profile) != 1 for profile in profiles):
            raise ValueError(f'Invalid Dolby Vision profiles: {name}')

    def canonical(element):
        return (element.tag, tuple(sorted(element.attrib.items())),
                (element.text or '').strip(), tuple(canonical(child) for child in element))

    def unchanged_codecs(tree):
        return [canonical(codec) for codec in tree.iter('MediaCodec')
                if codec.get('name') not in targets]

    if unchanged_codecs(before) != unchanged_codecs(after):
        raise ValueError('Dolby Vision fixup changed an unrelated codec')
    path.write_text(result)


def fixup_codec2_store_allocation(ctx, file, file_path, *args, **kwargs):
    """Match the COS 17 video service allocation to PixelOS's 0x160-byte store."""
    # The service allocates ComponentStore itself before calling the
    # source-built libcodec2_aidl constructor. COS uses 0x150 bytes, but the
    # current class needs 0x160: its roster root/size occupy 0x150/0x158.
    # Match malloc + argument setup + constructor call as well as the size.
    # Reject other builds instead of silently leaving a heap overflow in place.
    path = Path(file_path)
    original = bytes.fromhex('002a805268040094e1230091f40300aa5f040094')
    # AArch64: mov w0, #0x150 -> mov w0, #0x160.
    replacement = bytes.fromhex('002c8052') + original[4:]
    data = path.read_bytes()
    old_count, new_count = data.count(original), data.count(replacement)
    if old_count == 0 and new_count == 1:
        return
    if old_count != 1 or new_count != 0:
        raise ValueError(f'{path.name}: unexpected Codec2 store allocation; re-audit ABI')
    path.write_bytes(data.replace(original, replacement, 1))


blob_fixups: blob_fixups_user_type = {
    'odm/bin/hw/vendor.oplus.hardware.biometrics.fingerprint@2.1-service_uff': blob_fixup()
        .add_needed('libshims_aidl_fingerprint_v3.oplus.so'),
    (
        'odm/bin/touchDaemon',
        'odm/bin/hw/vendor.oplus.hardware.biometrics.fingerprint@2.1-service_uff',
        'vendor/lib64/hw/libaudioeffecthal.qti.so',
    ): blob_fixup()
        .replace_needed('libtinyxml2.so', 'libtinyxml2-v34.so'),
    'odm/etc/init/init.network.rc': blob_fixup()
        .regex_replace(r'/\* (Huo\.Chen@SYSTEM\.RF, 2024/09/06, Add for ICC) \*/', r'# \1'),
    'product/etc/sysconfig/com.android.hotwordenrollment.common.util.xml': blob_fixup()
        .regex_replace('/my_product', '/product'),
    'system_ext/bin/horae': blob_fixup()
        .replace_needed('libprotobuf-cpp-lite-6.33.5.so', 'libprotobuf-cpp-lite-6.33.5-absl20260526.so'),
    'system_ext/lib64/libwfdavenhancements.so': blob_fixup()
        .binary_regex_replace(b'\xe8\\\x5e\x40\xf9', b'\xe8\x5a\x40\xf9'),
    'system_ext/lib64/libwfdservice.so': blob_fixup()
        .replace_needed('android.media.audio.common.types-V4-cpp.so', 'android.media.audio.common.types-V6-cpp.so'),
    'vendor/bin/hw/vendor.qti.media.c2@1.0-service': blob_fixup()
        .call(fixup_codec2_store_allocation, need_tmp_dir=False),
    'vendor/bin/system_dlkm_modprobe.sh': blob_fixup()
        .regex_replace(r'.*\bzram or zsmalloc\b.*\n', '')
        .regex_replace(r'-e "zram" -e "zsmalloc"', ''),
    'vendor/bin/vendor_modprobe.sh': blob_fixup()
        .regex_replace(r'\n.*OPLUS_FEATURE_WIFI_FTM[\s\S]*?OPLUS_FEATURE_WIFI_FTM.*\n', ''),
    'vendor/etc/clstc_config_library.xml': blob_fixup()
        .regex_replace(r'\n.*OPLUS_FEATURE_DSIPLAY[\s\S]*?OPLUS_FEATURE_DSIPLAY.*\n', ''),
    'vendor/etc/media_codecs_sun.xml': blob_fixup()
        .regex_replace('.*media_codecs_(c2_audio|google_audio|google_c2|google_telephony|google_video).*\n', '')
        .regex_replace('media_codecs_vendor_audio', 'media_codecs_dolby_vision')
        .call(fixup_dolby_vision_codecs, need_tmp_dir=False),
    # tuna_v0 ships no Dolby Vision encoder, so skip the sun-only DV fixup.
    'vendor/etc/media_codecs_tuna_v0.xml': blob_fixup()
        .regex_replace('.*media_codecs_(c2_audio|google_audio|google_c2|google_telephony|google_video).*\n', '')
        .regex_replace('media_codecs_vendor_audio', 'media_codecs_dolby_vision'),
    (
        'vendor/lib64/libVoiceSdk.so',
        'vendor/lib64/libcapiv2uvvendor.so',
        'vendor/lib64/liblistensoundmodel2vendor.so',
    ): blob_fixup()
        .replace_needed('libtensorflowlite_c.so', 'libtensorflowlite_c_vendor.so'),
    'vendor/lib64/libaudioserviceexampleimpl.so': blob_fixup()
        .add_needed('libaudioutils_shim.so')
        .add_needed('libbluetooth_audio_session_aidl_shim.so')
        .binary_regex_replace(
            b'BluetoothAudioSession14GetAudioConfigEv',
            b'BluetoothAudioSession14GetAudioConfV4Ev',
        ),
    (
        'vendor/lib64/libhwcsensor.so',
        'vendor/lib64/libsdmclient.so',
    ): blob_fixup()
        .replace_needed('vendor.qti.hardware.display.config-V11-ndk.so', 'vendor.qti.hardware.display.config-V12-ndk.so'),
    (
        'vendor/lib64/libloc_api_v02.so',
        'vendor/lib64/libloc_core.so',
    ): blob_fixup()
        .add_needed('libbase.so'),
    'vendor/lib64/libwfdmmsrc_proprietary.so': blob_fixup()
        .replace_needed('android.media.audio.common.types-V2-ndk.so', 'android.media.audio.common.types-V3-ndk.so'),
}  # fmt: skip

module = ExtractUtilsModule(
    'sm8750-common',
    'oneplus',
    blob_fixups=blob_fixups,
    lib_fixups=lib_fixups,
    namespace_imports=namespace_imports,
)

module.add_proprietary_file('proprietary-files-phone.txt').add_copy_files_guard(
    'TARGET_IS_TABLET', 'true', invert=True
)

if __name__ == '__main__':
    utils = ExtractUtils.device(module)
    utils.run()
