import pandas as pd
import re
import concurrent.futures
import os
import json
import requests
import yaml
import ipaddress
import subprocess
import tempfile

# 映射字典
MAP_DICT = {'DOMAIN-SUFFIX': 'domain_suffix', 'HOST-SUFFIX': 'domain_suffix', 'DOMAIN': 'domain', 'HOST': 'domain', 'host': 'domain',
            'DOMAIN-KEYWORD':'domain_keyword', 'HOST-KEYWORD': 'domain_keyword', 'host-keyword': 'domain_keyword', 'IP-CIDR': 'ip_cidr',
            'ip-cidr': 'ip_cidr', 'IP-CIDR6': 'ip_cidr', 
            'IP6-CIDR': 'ip_cidr','SRC-IP-CIDR': 'source_ip_cidr', 'GEOIP': 'geoip', 'DST-PORT': 'port',
            'SRC-PORT': 'source_port', "URL-REGEX": "domain_regex", "DOMAIN-REGEX": "domain_regex"}

def read_yaml_from_url(url):
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    yaml_data = yaml.safe_load(response.text)
    return yaml_data

def read_list_from_url(url):
    df = pd.read_csv(url, header=None, names=['pattern', 'address', 'other', 'other2', 'other3'])
    filtered_rows = []
    rules = []
    # 处理逻辑规则
    if 'AND' in df['pattern'].values:
        and_rows = df[df['pattern'].str.contains('AND', na=False)]
        for _, row in and_rows.iterrows():
            rule = {
                "type": "logical",
                "mode": "and",
                "rules": []
            }
            pattern = ",".join(row.values.astype(str))
            components = re.findall(r'\((.*?)\)', pattern)
            for component in components:
                for keyword in MAP_DICT.keys():
                    if keyword in component:
                        match = re.search(f'{keyword},(.*)', component)
                        if match:
                            value = match.group(1)
                            rule["rules"].append({
                                MAP_DICT[keyword]: value
                            })
            rules.append(rule)
    for index, row in df.iterrows():
        if 'AND' not in row['pattern']:
            filtered_rows.append(row)
    df_filtered = pd.DataFrame(filtered_rows, columns=['pattern', 'address', 'other', 'other2', 'other3'])
    return df_filtered, rules

def is_ipv4_or_ipv6(address):
    try:
        ipaddress.IPv4Network(address)
        return 'ipv4'
    except ValueError:
        try:
            ipaddress.IPv6Network(address)
            return 'ipv6'
        except ValueError:
            return None

def parse_and_convert_to_dataframe(link):
    rules = []
    # 根据链接扩展名分情况处理
    if link.endswith('.yaml') or link.endswith('.txt'):
        try:
            yaml_data = read_yaml_from_url(link)
        except yaml.YAMLError:
            return read_list_from_url(link)
        else:
            rows = []
            if isinstance(yaml_data, dict):
                items = yaml_data['payload']
                if not isinstance(items, list):
                    raise ValueError(f"Expected a payload list in {link}")
            elif isinstance(yaml_data, str):
                lines = yaml_data.splitlines()
                line_content = lines[0]
                items = line_content.split()
            else:
                raise ValueError(f"Expected rules in {link}")
            for item in items:
                address = item.strip("'")
                if ',' not in item:
                    if is_ipv4_or_ipv6(item):
                        pattern = 'IP-CIDR'
                    else:
                        if address.startswith('+') or address.startswith('.'):
                            pattern = 'DOMAIN-SUFFIX'
                            address = address[1:]
                            if address.startswith('.'):
                                address = address[1:]
                        else:
                            pattern = 'DOMAIN'
                else:
                    pattern, address = item.split(',', 1)
                    if MAP_DICT.get(pattern.strip()) in ('domain', 'domain_suffix', 'domain_keyword'):
                        address = address.split(',', 1)[0]
                rows.append({'pattern': pattern.strip(), 'address': address.strip(), 'other': None})
            df = pd.DataFrame(rows, columns=['pattern', 'address', 'other'])
    else:
        df, rules = read_list_from_url(link)
    return df, rules

def normalize_cidr(address):
    parts = address.split(',')
    cidr = parts[0].strip()
    if any(part.strip().lower() != 'no-resolve' for part in parts[1:]):
        raise ValueError(f"Unsupported CIDR option: {address}")
    ipaddress.ip_network(cidr, strict=False)
    return cidr

def normalize_cidr_row(row):
    parts = [row['address']]
    parts.extend(str(row[column]) for column in ('other', 'other2', 'other3')
                 if column in row and pd.notna(row[column]) and str(row[column]).strip())
    return normalize_cidr(','.join(parts))

# 对字典进行排序，含list of dict
def sort_dict(obj):
    if isinstance(obj, dict):
        return {k: sort_dict(obj[k]) for k in sorted(obj)}
    elif isinstance(obj, list) and all(isinstance(elem, dict) for elem in obj):
        return sorted([sort_dict(x) for x in obj], key=lambda d: sorted(d.keys())[0])
    elif isinstance(obj, list):
        return sorted(sort_dict(x) for x in obj)
    else:
        return obj

def parse_list_file(link, output_directory):
    try:
        with concurrent.futures.ThreadPoolExecutor() as executor:
            results= list(executor.map(parse_and_convert_to_dataframe, [link]))  # 使用executor.map并行处理链接, 得到(df, rules)元组的列表
            dfs = [df for df, rules in results]   # 提取df的内容
            rules_list = [rules for df, rules in results]  # 提取逻辑规则rules的内容
            df = pd.concat(dfs, ignore_index=True)  # 拼接为一个DataFrame
        df = df[~df['pattern'].str.contains('#')].reset_index(drop=True)  # 删除pattern中包含#号的行
        df = df[df['pattern'].isin(MAP_DICT.keys())].reset_index(drop=True)  # 删除不在字典中的pattern
        df = df.drop_duplicates().reset_index(drop=True)  # 删除重复行
        df['pattern'] = df['pattern'].replace(MAP_DICT)  # 替换pattern为字典中的值
        if df.empty:
            raise ValueError("No supported rules found")
        cidr_rows = df['pattern'].isin(['ip_cidr', 'source_ip_cidr'])
        if cidr_rows.any():
            df.loc[cidr_rows, 'address'] = df.loc[cidr_rows].apply(normalize_cidr_row, axis=1)
        os.makedirs(output_directory, exist_ok=True)  # 创建自定义文件夹

        result_rules = {"version": 1, "rules": []}
        domain_entries = []
        for pattern, addresses in df.groupby('pattern')['address'].apply(list).to_dict().items():
            if pattern == 'domain_suffix':
                rule_entry = {pattern: [address.strip() for address in addresses]}
                result_rules["rules"].append(rule_entry)
                # domain_entries.extend([address.strip() for address in addresses])  # 1.9以下的版本需要额外处理 domain_suffix
            elif pattern == 'domain':
                domain_entries.extend([address.strip() for address in addresses])
            else:
                rule_entry = {pattern: [address.strip() for address in addresses]}
                result_rules["rules"].append(rule_entry)
        # 删除 'domain_entries' 中的重复值
        domain_entries = list(set(domain_entries))
        if domain_entries:
            result_rules["rules"].insert(0, {'domain': domain_entries})

        # 处理逻辑规则
        """
        if rules_list[0] != "[]":
            result_rules["rules"].extend(rules_list[0])
        """

        # 使用 output_directory 拼接完整路径
        file_name = os.path.join(output_directory, f"{os.path.basename(link).split('.')[0]}.json")
        srs_path = os.path.splitext(file_name)[0] + ".srs"
        with tempfile.TemporaryDirectory(dir=output_directory) as temp_dir:
            temp_json = os.path.join(temp_dir, os.path.basename(file_name))
            temp_srs = os.path.join(temp_dir, os.path.basename(srs_path))
            with open(temp_json, 'w', encoding='utf-8') as output_file:
                json.dump(sort_dict(result_rules), output_file, ensure_ascii=False, indent=2)
            subprocess.run(['sing-box', 'rule-set', 'compile', '--output', temp_srs, temp_json], check=True)
            if not os.path.isfile(temp_srs) or os.path.getsize(temp_srs) == 0:
                raise RuntimeError("sing-box did not produce a compiled rule set")
            os.replace(temp_json, file_name)
            os.replace(temp_srs, srs_path)
        return file_name
    except Exception as exc:
        raise RuntimeError(f"Failed to convert {link}") from exc

def main():
    with open("../links.txt", 'r', encoding='utf-8') as links_file:
        links = links_file.read().splitlines()

    links = [link.strip() for link in links if link.strip() and not link.strip().startswith("#")]
    names = [os.path.basename(link).split('.')[0] for link in links]
    if not links or len(names) != len(set(names)):
        raise ValueError("Rule links must be nonempty and have unique output names")

    output_dir = os.environ.get("RULE_OUTPUT_DIR", "./")
    for link in links:
        parse_list_file(link, output_directory=output_dir)

if __name__ == '__main__':
    main()
