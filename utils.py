import os
import sys
import platform
import socket
import uuid
import json
import jwt
import requests
import datetime
import shutil
import subprocess
import tarfile
from pathlib import Path

from eyeflow_sdk.log_obj import CONFIG, log
from eyeflow_sdk import jetson_utils
from eyeflow_sdk import edge_client

os.environ["CUDA_MODULE_LOADING"] = "LAZY"

proxies = {}
if "proxies" in CONFIG:
    proxies = CONFIG["proxies"]
#----------------------------------------------------------------------------------------------------------------------------------

def download_file(url, local_filename):
    os.makedirs(os.path.dirname(local_filename), exist_ok=True)
    with requests.get(url, stream=True, proxies=proxies) as r:
        r.raise_for_status()

        if os.path.isfile(local_filename):
            os.remove(local_filename)

        with open(local_filename, 'wb') as f:
            for chunk in r.iter_content(chunk_size=8192):
                # If you have chunk encoded response uncomment 'if' and set chunk_size parameter to None.
                #if chunk:
                f.write(chunk)
# ---------------------------------------------------------------------------------------------------------------------------------


def download_pack(app_token, pack, pack_folder, arch, os_version):
    try:
        log.info(f'Download pack {pack["name"]}-{arch}')

        folder_path = Path(pack_folder)
        if not folder_path.is_dir():
            folder_path.mkdir(parents=True, exist_ok=True)

        endpoint = jwt.decode(app_token, options={"verify_signature": False})['endpoint']
        url = f'{endpoint}/pack/{pack["id"]}/arch/{arch}/os/{os_version}/?version={pack["version"]}'
        msg_headers = {'Authorization' : f'Bearer {app_token}'}
        payload = {"download_url": True}
        response = requests.get(url, headers=msg_headers, params=payload, proxies=proxies)

        if response.status_code != 200:
            log.error(f'Failing downloading pack {pack["name"]}: {response.json()}')
            return None, None

        pack_doc = response.json()
        dest_filename = os.path.join(folder_path, pack_doc["filename"])
        download_file(pack_doc["download_url"], dest_filename)
        return pack_doc, dest_filename

    except requests.ConnectionError as error:
        log.error(f'Failing downloading pack: {pack["name"]}. Connection error: {error}')
        return None, None
    except requests.Timeout as error:
        log.error(f'Failing downloading pack: {pack["name"]}. Timeout: {error}')
        return None, None
    except Exception as excp:
        log.error(f'Failing downloading pack: {pack["name"]} - {excp}')
        return None, None
# ---------------------------------------------------------------------------------------------------------------------------------


def get_pack(app_token, pack, arch, os_version):
    try:
        # log.info(f'Get pack {pack["name"]}-{arch}')

        endpoint = jwt.decode(app_token, options={"verify_signature": False})['endpoint']
        url = f'{endpoint}/pack/{pack["id"]}/arch/{arch}/os/{os_version}'
        msg_headers = {'Authorization' : f'Bearer {app_token}'}
        payload = {"download_url": False}
        response = requests.get(url, headers=msg_headers, params=payload, proxies=proxies)

        if response.status_code != 200:
            log.error(f'Failing in get pack {pack["name"]}: {response.json()}')
            return None

        return response.json()

    except requests.ConnectionError as error:
        log.error(f'Failing in get pack: {pack["name"]}. Connection error: {error}')
        return None
    except requests.Timeout as error:
        log.error(f'Failing in get pack: {pack["name"]}. Timeout: {error}')
        return None
    except Exception as excp:
        log.error(f'Failing in get pack: {pack["name"]} - {excp}')
        return None
# ---------------------------------------------------------------------------------------------------------------------------------


def install_pack(pack_doc, filename):
    try:
        log.info(f'Installing pack {pack_doc["pack_name"]} - version: {pack_doc["version"]}')

        pack_folder = os.path.join(os.path.dirname(filename), pack_doc["pack_name"])
        if os.path.isdir(pack_folder):
            shutil.rmtree(pack_folder)

        with tarfile.open(filename, 'r') as tar:
            tar.extractall(pack_folder)

        setup_script = os.path.join(pack_folder, "setup.sh")
        if not os.path.isfile(setup_script):
            raise Exception(f"Pack does not have a setup script: {setup_script}")

        ret = subprocess.run(f"cd {pack_folder} && sh setup.sh", capture_output=True, shell=True)
        # log.info(f"Setup result: {ret.returncode}, {ret.stdout.decode()}, {ret.stderr.decode()}")
        if ret.returncode != 0:
            err = f"Pack install fail: {ret.returncode}, {ret.stdout.decode()}, {ret.stderr.decode()}"
            log.error(err)

        return ret.returncode, ret.stdout.decode(), ret.stderr.decode()
    except Exception as excp:
        err = f'Failing installing pack: {pack_doc["pack_name"]} - {excp}'
        log.error(err)
        return 1, "", err
# ---------------------------------------------------------------------------------------------------------------------------------


def _manifest_filename():
    return os.path.join(CONFIG["file-service"]["data_folder"], "edge_manifest.json")
# ---------------------------------------------------------------------------------------------------------------------------------


def get_edge_manifest(required=True):
    """
    Installed packs: {pack_id: {"info": {name, version, date}, "dependencies": {...}}}
    If the manifest does not exist: exit when required, else return an empty manifest.
    """
    manifest_filename = _manifest_filename()
    if not os.path.isfile(manifest_filename):
        if not required:
            return {}

        log.error(f"Could not find the manifest file: {manifest_filename}. Need to generate first")
        sys.exit(1)

    with open(manifest_filename, 'r') as fp:
        return json.load(fp)
# ---------------------------------------------------------------------------------------------------------------------------------


def update_edge_manifest(component_doc):
    packs = get_edge_manifest(required=False)
    if "dependencies" not in component_doc:
        log.error(f"Component has not 'dependencies': {component_doc['pack_name']}")
        component_doc["dependencies"] = {}

    for dep in component_doc["dependencies"]:
        if dep == "edge_sdk_libs" and component_doc["dependencies"][dep]["min"] == "24.01.28":
            component_doc["dependencies"][dep]["min"] = "1.0.0"
            component_doc["dependencies"][dep]["max"] = "1.*"
        if dep == "eyeflow_edge" and component_doc["dependencies"][dep]["max"] == "0.9.63":
            component_doc["dependencies"][dep]["max"] = "0.9.*"

    packs[component_doc["pack_id"]] = {
        "info": {
            "name": component_doc["pack_name"],
            "version": component_doc["version"],
            "date": datetime.datetime.strptime(component_doc["filedate"], "%Y-%m-%dT%H:%M:%S.%f%z")
        },
        "dependencies": component_doc["dependencies"]
    }

    manifest_filename = _manifest_filename()
    os.makedirs(os.path.dirname(manifest_filename), exist_ok=True)
    with open(manifest_filename, 'w') as fp:
        json.dump(packs, fp, default=str, indent=2)
# ---------------------------------------------------------------------------------------------------------------------------------


def check_dependencies(dependencies, packs, pack_names):
    """
    Return the list of dependencies that are not installed or whose installed version is outside [min, max].
    """
    dep_list = []
    for dep in dependencies:
        if dep not in pack_names:
            log.info(f"Need dependency for pack: {dep}")
            dep_list.append({
                "pack_name": dep,
                "pack_id": dependencies[dep]["pack_id"] if "pack_id" in dependencies[dep] else "",
                "version": dependencies[dep]["min"]}
            )
            continue

        dep_ver_min = dependencies[dep]["min"].split(".")
        dep_ver_max = dependencies[dep]["max"].split(".")

        if dep == "edge_sdk_libs" and dep_ver_min[0] == '2':
            dep_ver_min[0] = '24'
            dep_ver_min[1] = '*'
            dep_ver_max[0] = '25'
            dep_ver_max[1] = '*'

        pack_version = packs[pack_names[dep]]["info"]["version"].split(".")
        pack_ver_int = 0
        dep_ver_min_int = 0
        dep_ver_max_int = 0
        for level in range(3):
            if level >= len(dep_ver_min):
                dep_ver_min_int *= 1000
            elif dep_ver_min[level] == "*":
                dep_ver_min_int *= 1000
            else:
                dep_ver_min_int = (dep_ver_min_int * 1000) + int(dep_ver_min[level])

            if level >= len(dep_ver_max):
                dep_ver_max_int = (dep_ver_max_int * 1000) + 999
            elif dep_ver_max[level] == "*":
                dep_ver_max_int = (dep_ver_max_int * 1000) + 999
            else:
                dep_ver_max_int = (dep_ver_max_int * 1000) + int(dep_ver_max[level])

            if level >= len(pack_version):
                pack_ver_int *= 1000
            else:
                pack_ver_int = (pack_ver_int * 1000) + int(pack_version[level])

        if pack_ver_int < dep_ver_min_int or pack_ver_int > dep_ver_max_int:
            dep_list.append({
                "pack_name": dep,
                "pack_id": dependencies[dep]["pack_id"] if "pack_id" in dependencies[dep] else "",
                "version": dependencies[dep]["min"]}
            )

    return dep_list
# ---------------------------------------------------------------------------------------------------------------------------------


def get_model(app_token, dataset_id, model_folder, model_type="tensorflow"):
    local_doc = None
    try:
        # log.info(f"Check model {dataset_id}")

        local_cache = os.path.join(model_folder, dataset_id + '.json')
        if os.path.isfile(local_cache):
            with open(local_cache) as fp:
                local_doc = json.load(fp)

        endpoint = jwt.decode(app_token, options={"verify_signature": False})['endpoint']
        url = f"{endpoint}/published-model-v2/{dataset_id}/"
        msg_headers = {'Authorization' : f'Bearer {app_token}'}
        payload = {"download_url": False}
        response = requests.get(url, headers=msg_headers, params=payload, proxies=proxies)

        if response.status_code != 200:
            if local_doc:
                return local_doc

            log.error(f"Failing get model: {url} - {response.json()}")
            return None

        model_doc = response.json()
        if local_doc and model_doc["date"] == local_doc["date"]:
            return local_doc

        payload = {"download_url": True}
        response = requests.get(url, headers=msg_headers, params=payload, proxies=proxies)

        if response.status_code != 200:
            if local_doc:
                return local_doc

            log.error(f"Failing get model: {response.json()}")
            return None

        model_doc = response.json()

        if "model_list" not in model_doc:
            log.error(f"Get model response dont have model_list key: {model_doc}")
            raise Exception(f"Get model response dont have model_list key: {model_doc}")

        if len(model_doc["model_list"]):
            for model_data in model_doc["model_list"]:
                if model_data.get("type", "") == model_type:
                    download_url = model_data["download_url"]
                    dest_filename = os.path.join(model_folder, model_data["file"])
                    break
            else:
                log.warning(f"Did not find model type {model_type} in {dataset_id} document - {model_doc}")
                return model_doc
        else:
            log.warning(f"Model list is empty for dataset {dataset_id}")
            with open(local_cache, 'w') as fp:
                json.dump(model_doc, fp, default=str)
            return model_doc

        log.info(f"Download model {dataset_id} - Train date: {model_doc['date']}")
        download_file(download_url, dest_filename)

        # expand_file
        if (dest_filename.endswith('tar.gz')):
            if model_type == "onnx":
                folder_path = Path(model_folder)
            else:
                folder_path = Path(model_folder + '/' + dataset_id)

            if not folder_path.is_dir():
                folder_path.mkdir(parents=True, exist_ok=True)

            with tarfile.open(dest_filename, 'r') as tar:
                tar.extractall(folder_path)

            trt_file = os.path.join(model_folder, dataset_id + ".trt")
            if os.path.isfile(trt_file):
                os.remove(trt_file)

            os.remove(dest_filename)

        if os.path.isfile(local_cache):
            os.remove(local_cache)

        with open(local_cache, 'w') as fp:
            json.dump(model_doc, fp, default=str)

        return model_doc

    except requests.ConnectionError as error:
        if local_doc:
            return local_doc

        log.error(f'Failing get model dataset_id: {dataset_id}. Connection error: {error}')
        return None
    except requests.Timeout as error:
        if local_doc:
            return local_doc

        log.error(f'Failing get model dataset_id: {dataset_id}. Timeout: {error}')
        return None
    except Exception as excp:
        log.error(f'Failing get model dataset_id: {dataset_id} - {excp}')
        return None
# ---------------------------------------------------------------------------------------------------------------------------------


def update_models(app_token, flow_data):
    """
    Update models for processing flow
    """

    # log.info(f"Update models for flow")
    datasets_downloaded = []
    def down_model(dataset_id):
        if dataset_id in datasets_downloaded or len(dataset_id) != 24:
            return

        model_file = os.path.join(model_folder, dataset_id + ".onnx")
        info_file = os.path.join(model_folder, dataset_id + ".json")
        if os.path.isfile(info_file) and not os.path.isfile(model_file):
            os.remove(info_file)

        model_doc = get_model(app_token, dataset_id, model_folder=model_folder, model_type="onnx")
        datasets_downloaded.append(dataset_id)

        if "model_list" in model_doc and len(model_doc["model_list"]) == 0:
            log.warning(f"Empty model for dataset {dataset_id}")
            return

        # if not os.path.isfile(model_file):
        #     raise Exception(f'Model for dataset {dataset_id} not found at: {model_file}')


    model_folder = CONFIG["file-service"]["model"]
    if not os.path.isdir(model_folder):
        os.makedirs(model_folder, exist_ok=True)

    for comp in flow_data["nodes"]:
        if "dataset_id" in comp["options"]:
            down_model(comp["options"]["dataset_id"])

        if "classification_dataset_ids" in comp["options"]:
            for output in comp["options"]["classification_dataset_ids"]:
                down_model(comp["options"]["classification_dataset_ids"][output])
#----------------------------------------------------------------------------------------------------------------------------------


def upload_flow_extracts(app_token, flow_data, max_examples=100):
    """
    Upload extracts to datasets after processing video
    """
    datasets_uploaded = []

    def upextract(dataset_id):
        if dataset_id in datasets_uploaded or len(dataset_id) != 24:
            return

        extract_path = os.path.join(CONFIG["file-service"]["extract"], dataset_id)
        files_uploaded = os.listdir(extract_path)
        if not edge_client.upload_extract(
            app_token,
            dataset_id,
            extract_folder=CONFIG["file-service"]["extract"],
            max_files=max_examples,
            thumb_size=128
        ):
            log.error(f'Fail uploading extract {dataset_id}')

        log.info("Deleting files from: " + extract_path)
        for filename in files_uploaded:
            try:
                os.remove(os.path.join(extract_path, filename))
            except:
                pass

        datasets_uploaded.append(dataset_id)

    log.info(f"Upload extracts for flow")

    for comp in flow_data["nodes"]:
        if "dataset_id" in comp["options"] and comp["options"]["dataset_id"] not in datasets_uploaded:
            upextract(comp["options"]["dataset_id"])

        if "classification_dataset_ids" in comp["options"]:
            for output in comp["options"]["classification_dataset_ids"]:
                upextract(comp["options"]["classification_dataset_ids"][output])
#----------------------------------------------------------------------------------------------------------------------------------


def get_license(filename="edge.license"):
    # read app_token
    license_file = os.path.join(CONFIG["file-service"]["run_folder"], filename)
    if not os.path.isfile(license_file):
        log.error(f'Error: license_file not found {license_file}')
        raise Exception(f'Error: license_file not found {license_file}')

    with open(license_file, 'r') as fp:
        app_token = fp.read()

    key_file = os.path.join(CONFIG["file-service"]["run_folder"], "edge-key.pub")
    if not os.path.isfile(key_file):
        log.error(f'Error: token pub key not found {key_file}')
        raise Exception(f'Error: token pub key not found {key_file}')

    with open(key_file) as fp:
        public_key = fp.read()

    app_info = jwt.decode(app_token, public_key, algorithms=['RS256'])
    return app_info, app_token
#----------------------------------------------------------------------------------------------------------------------------------


def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # doesn't even have to be reachable
        s.connect(('10.255.255.255', 1))
        IP = s.getsockname()[0]
    except Exception:
        IP = '127.0.0.1'
    finally:
        s.close()
    return IP
#----------------------------------------------------------------------------------------------------------------------------------


DEFAULT_DEVICE_SN = "00000000-0000-0000-0000-000000000000"

_INVALID_SN_VALUES = {
    "",
    "none",
    "null",
    "0",
    "default string",
    "not specified",
    "not applicable",
    "not available",
    "to be filled by o.e.m.",
    "to be filled by oem",
    "system serial number",
    "chassis serial number",
    "serial number",
    "0123456789",
    "123456789",
    "03000200-0400-0500-0006-000700080009",
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
}


def _valid_sn(value):
    if not value:
        return None

    value = value.strip().strip("\x00").strip()
    if value.lower() in _INVALID_SN_VALUES:
        return None

    # all zeros / all 'f' (ignoring separators)
    chars = set(value.replace("-", "").replace(":", "").replace(" ", "").lower())
    if not chars or chars <= {"0"} or chars <= {"f"}:
        return None

    return value


def _read_sn_file(filename):
    try:
        if os.path.isfile(filename):
            with open(filename, 'r', errors='ignore') as fp:
                return _valid_sn(fp.read())
    except Exception:
        pass

    return None


def _run_sn_cmd(cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                # wmic-like output: "SerialNumber\n<value>"
                if line.lower() in ("serialnumber", "uuid"):
                    continue

                sn = _valid_sn(line)
                if sn:
                    return sn
    except Exception:
        pass

    return None


def get_device_sn():
    """
    Try several sources to get a unique serial number of the machine.
    Returns DEFAULT_DEVICE_SN when nothing could be found.
    """
    try:
        # DMI files (x86). product_uuid / product_serial usually require root
        for filename in [
            "/sys/class/dmi/id/product_uuid",
            "/sys/class/dmi/id/product_serial",
            "/sys/class/dmi/id/board_serial",
            "/sys/class/dmi/id/chassis_serial",
            # device-tree (ARM boards: Jetson, Raspberry Pi, etc)
            "/sys/firmware/devicetree/base/serial-number",
            "/proc/device-tree/serial-number",
        ]:
            sn = _read_sn_file(filename)
            if sn:
                return sn

        # dmidecode (works when running as root or with sudo without password)
        for cmd in [
            ["dmidecode", "-s", "system-uuid"],
            ["dmidecode", "-s", "system-serial-number"],
            ["dmidecode", "-s", "baseboard-serial-number"],
            ["sudo", "-n", "dmidecode", "-s", "system-uuid"],
            ["sudo", "-n", "dmidecode", "-s", "system-serial-number"],
        ]:
            if shutil.which(cmd[0]):
                sn = _run_sn_cmd(cmd)
                if sn:
                    return sn

        # CPU serial (Raspberry Pi and some ARM boards)
        try:
            if os.path.isfile("/proc/cpuinfo"):
                with open("/proc/cpuinfo", 'r', errors='ignore') as fp:
                    for line in fp:
                        if line.lower().startswith("serial"):
                            sn = _valid_sn(line.split(":", 1)[-1])
                            if sn:
                                return sn
        except Exception:
            pass

        # OS machine-id (stable per installation, readable by any user)
        for filename in ["/etc/machine-id", "/var/lib/dbus/machine-id"]:
            sn = _read_sn_file(filename)
            if sn:
                return sn

        # MAC address based id (uuid.getnode returns a random value with multicast bit set when it fails)
        node = uuid.getnode()
        if not (node >> 40) & 0x01:
            return str(uuid.UUID(int=node))
    except Exception:
        pass

    return DEFAULT_DEVICE_SN
#----------------------------------------------------------------------------------------------------------------------------------


def get_device_info():
    plat_info = platform.platform().split('-')
    if plat_info[0] != "Linux":
        raise Exception(f"Invalid platform: {plat_info[0]}")

    if "aarch64" in plat_info:
        idx = plat_info.index("aarch64")
        device_arch = f"{plat_info[idx - 1]}-{plat_info[idx]}"
        device_sn = jetson_utils.get_jetson_module_sn()
    elif "x86_64" in plat_info:
        idx = plat_info.index("x86_64")
        device_arch = f"{plat_info[idx - 1]}-{plat_info[idx]}"
        device_sn = get_device_sn()
    # 'WSL2-x86_64'
    else:
        raise Exception(f"Invalid device_architecture: {'-'.join(plat_info)}")

    sys_info = {
        "hostname": socket.gethostname(),
        "ip": get_ip(),
        "device_sn": device_sn,
        "device_architecture": device_arch
    }

    node_id = uuid.getnode()
    if node_id == uuid.getnode():
        sys_info["node_id"] = node_id

    return sys_info
#----------------------------------------------------------------------------------------------------------------------------------


def get_device_arch():
    plat_info = platform.platform().split('-')
    if plat_info[0] != "Linux":
        raise Exception(f"Invalid platform: {plat_info[0]}")

    if "aarch64" in plat_info:
        idx = plat_info.index("aarch64")
        return f"{plat_info[idx]}"
    elif "x86_64" in plat_info:
        idx = plat_info.index("x86_64")
        return f"{plat_info[idx]}"
#----------------------------------------------------------------------------------------------------------------------------------


def get_os_version():
    with open("/etc/os-release", 'r') as fp:
        text = fp.readlines()

    os_name = None
    version = None
    for lin in text:
        if lin.startswith("VERSION_ID="):
            lin = lin.replace('\n', '')
            version = lin.split('=')[-1].replace('"', '')
        elif lin.startswith("ID="):
            lin = lin.replace('\n', '')
            os_name = lin.split('=')[-1].replace('"', '')

    return f"{os_name}-{version}"
#----------------------------------------------------------------------------------------------------------------------------------


def check_license(license_info):
    device_info = get_device_info()
    # if license_info.get("device_architecture"):
    #     if device_info["device_architecture"] != license_info["device_architecture"]:
    #         raise Exception("Invalid license for device")

    if license_info.get("device_sn"):
        if device_info["device_sn"] != license_info["device_sn"]:
            if device_info["device_architecture"] == "generic-x86_64" and not device_info["device_sn"]:
                log.warning("Must run as root")
            else:
                raise Exception("Invalid license for device")
#----------------------------------------------------------------------------------------------------------------------------------


def get_edge_data(app_token):
    try:
        log.info(f"Get edge_data")
        endpoint = jwt.decode(app_token, options={"verify_signature": False})['endpoint']
        msg_headers = {'Authorization' : f'Bearer {app_token}'}
        response = requests.get(f"{endpoint}", headers=msg_headers, proxies=proxies)

        if response.status_code != 200:
            log.error(f"Failing get edge_data: {response.json()}")
            return None

        return response.json()

    except requests.ConnectionError as error:
        log.error(f'Failing get edge_data. Connection error: {error}')
        return None
    except requests.Timeout as error:
        log.error(f'Failing get edge_data. Timeout: {error}')
        return None
    except Exception as excp:
        log.error(f'Failing get edge_data - {excp}')
        return None
#----------------------------------------------------------------------------------------------------------------------------------
