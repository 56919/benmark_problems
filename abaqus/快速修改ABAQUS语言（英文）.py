import os


def modify_locale_file(file_path, zh_cn_value):
    """
    Modify the `zh_CN` value in the [Default] section of the locale.txt file.

    Parameters:
    file_path (str): The path to the locale.txt file.
    zh_cn_value (int): The value to set for zh_CN (1 for Chinese, 0 for English).
    """
    if not os.path.exists(file_path):
        print(f"Error: File '{file_path}' does not exist.")
        return

    with open(file_path, 'r', encoding='utf-8') as file:
        lines = file.readlines()

    in_default_section = False
    for i, line in enumerate(lines):
        if line.strip() == "[Default]":
            in_default_section = True
        elif in_default_section:
            if line.strip().startswith("zh_CN"):
                lines[i] = f"zh_CN = {zh_cn_value}\n"
                break
            # Exit the section if another section starts
            elif line.strip().startswith("["):
                break

    # Write the modified content back to the file
    with open(file_path, 'w', encoding='utf-8') as file:
        file.writelines(lines)

    if zh_cn_value == 0:
        print("ABAQUS语言已修改为英文")
    elif zh_cn_value == 1:
        print("ABAQUS语言已修改为中文")


file_path = r"D:\\SIMULIA\\EstProducts\\2021\\win_b64\\SMA\\Configuration\\locale.txt"
zh_cn_value = 0  # Set to 1 for Chinese, 0 for English
modify_locale_file(file_path, zh_cn_value)