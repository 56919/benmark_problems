import os
import csv
from jinja2 import Template
import subprocess


def read_replay_error(work_dir):
    replay_path = os.path.join(work_dir, "abaqus.rpy")
    if not os.path.exists(replay_path):
        return None

    with open(replay_path, "r", encoding="mbcs", errors="replace") as replay:
        lines = replay.readlines()

    error_lines = [
        line.rstrip()
        for line in lines
        if line.startswith("#*") or "Traceback" in line or "Error:" in line
    ]

    if error_lines:
        return "\n".join(error_lines[-20:])

    return "".join(lines[-30:])

class AbaqusScriptGenerator:
    """
    Abaqus 脚本生成器

    功能：
    1. 接收梁截面 index 和柱截面 index
    2. 从 CSV 中读取对应的截面名称
    3. 创建 frame_柱序号_梁序号 工作目录
    4. 基于 Jinja2 模板生成 Abaqus 运行脚本
    """

    def __init__(
            self,
            beam_index,
            column_index,
            root_dir=r"F:\CAE\ceshi",
            csv_file=r"F:\projects\PyChramProjects\benmark_problems\bay2_story_3_frame\abaqus_I_profile_data.csv",
            template_file="abaqus_template.jinja2",
            output_filename="run_abaqus_model.py",
            result_filename="member_strength_results.csv"
    ):
        self.beam_index = beam_index
        self.column_index = column_index

        self.root_dir = root_dir
        self.csv_file = csv_file
        self.template_file = template_file
        self.output_filename = output_filename
        self.result_filename = result_filename

        self.beam_profile = None
        self.column_profile = None
        self.work_dir = None
        self.output_path = None

    def get_profile_name_by_index(self, target_index):
        """
        根据输入的 index 序号，从 CSV 文件中查找对应的 Designation 截面名称
        """
        if not os.path.exists(self.csv_file):
            raise FileNotFoundError(f"CSV 文件不存在: {self.csv_file}")

        target_index_str = str(target_index).strip()

        with open(self.csv_file, "r", encoding="utf-8") as f:
            sample = f.read(2048)
            f.seek(0)

            delimiter = "\t" if "\t" in sample else ","
            reader = csv.reader(f, delimiter=delimiter)

            for row in reader:
                if not row:
                    continue

                row = [cell.strip() for cell in row]

                if row[0].startswith("#") or "Designation" in row:
                    continue

                if row[0] == target_index_str:
                    if len(row) > 1:
                        return row[1]
                    else:
                        raise ValueError(
                            f"Index {target_index} 对应的行缺少 Designation 数据。"
                        )

        raise KeyError(f"在 CSV 文件中未找到 Index 为 '{target_index}' 的截面数据。")

    def prepare_work_dir(self):
        """
        创建 Abaqus 工作目录

        目录命名规则：
        frame_柱截面序号_梁截面序号
        """
        sub_dir_name = f"frame_{self.column_index}_{self.beam_index}"
        self.work_dir = os.path.join(self.root_dir, sub_dir_name)

        os.makedirs(self.work_dir, exist_ok=True)

        self.output_path = os.path.join(
            self.work_dir,
            self.output_filename
        )

    def load_profiles(self):
        """
        从 CSV 文件中读取梁、柱截面名称
        """

        self.beam_profile = self.get_profile_name_by_index(self.beam_index)
        self.column_profile = self.get_profile_name_by_index(self.column_index)

        print(
            f"映射成功，等待计算进行: "
            f"柱({self.column_index}) -> {self.column_profile} | "
            f"梁({self.beam_index}) -> {self.beam_profile}"
        )

    def load_template(self):
        """
        读取 Jinja2 模板文件
        """
        if not os.path.exists(self.template_file):
            raise FileNotFoundError(f"找不到模板文件: {self.template_file}")

        with open(self.template_file, "r", encoding="utf-8") as tf:
            return tf.read()

    def render_template(self, template_content):
        """
        渲染 Jinja2 模板
        """

        template = Template(template_content)

        rendered_script = template.render(
            beam_profile=self.beam_profile,
            column_profile=self.column_profile,
            work_dir=self.work_dir
        )

        return rendered_script

    def write_script(self, rendered_script):
        """
        将渲染后的 Abaqus 脚本写入工作目录
        """
        with open(self.output_path, "w", encoding="utf-8") as of:
            of.write(rendered_script)

    def generate_script(self):
        """
        主控方法：
        创建目录、读取截面、渲染模板、写入脚本
        """
        try:
            self.prepare_work_dir()
            self.load_profiles()

            template_content = self.load_template()
            rendered_script = self.render_template(template_content)

            self.write_script(rendered_script)

            return self.output_path

        except Exception as e:
            print(f"生成 Abaqus 脚本失败: {e}")
            return None

    def check_member_strength_results(self):
        """
        读取 member_strength_results.csv，打印：
        1. 是否所有杆件均满足强度要求
        2. 若不满足，指出是哪根杆件、哪个位置、哪个验算项出问题
        3. 梁用钢量、柱用钢量、总用钢量
        """
        if self.work_dir is None:
            raise RuntimeError("work_dir 尚未初始化，请先生成或运行 Abaqus 脚本。")

        result_path = os.path.join(self.work_dir, self.result_filename)

        if not os.path.exists(result_path):
            print(f"[结果检查失败] 未找到结果文件: {result_path}")
            return False

        def to_float(value, default=0.0):
            try:
                if value is None or str(value).strip() == "":
                    return default
                return float(value)
            except Exception:
                return default

        with open(result_path, "r", encoding="utf-8-sig", errors="replace") as f:
            sample = f.read(2048)
            f.seek(0)

            delimiter = "\t" if "\t" in sample else ","
            reader = csv.DictReader(f, delimiter=delimiter)
            rows = list(reader)

        if not rows:
            print("[结果检查失败] member_strength_results.csv 为空。")
            return False

        failed_rows = []
        beam_mass = 0.0
        column_mass = 0.0
        other_mass = 0.0

        beam_weight = 0.0
        column_weight = 0.0
        other_weight = 0.0

        for row in rows:
            member_type = str(row.get("Member_Type", "")).strip().upper()
            status = str(row.get("Status", "")).strip().upper()

            mass = to_float(row.get("Mass_kg"))
            weight = to_float(row.get("Weight_N"))

            if member_type == "BEAM":
                beam_mass += mass
                beam_weight += weight
            elif member_type == "COLUMN":
                column_mass += mass
                column_weight += weight
            else:
                other_mass += mass
                other_weight += weight

            if status != "OK":
                failed_rows.append(row)

        total_mass = beam_mass + column_mass + other_mass
        total_weight = beam_weight + column_weight + other_weight

        print("[强度检查结果]")

        if not failed_rows:
            print("全部杆件 OK。")
        else:
            print(f"存在 {len(failed_rows)} 根杆件不满足要求：")

            for row in failed_rows:
                member_id = row.get("Member_ID", "")
                member_type = row.get("Member_Type", "")
                profile = row.get("Profile", "")
                status = row.get("Status", "")

                worst_element = row.get("Worst_Element", "")
                segment_id = row.get("Segment_ID", "")
                segment_xi = row.get("Segment_Local_Xi", "")
                element_xi = row.get("Element_Mid_Xi", "")

                interaction = row.get("Worst_InteractionRatio", "")
                formula = row.get("Formula", "")
                limit_state = row.get("F2_LimitState", "")

                pu = row.get("Pu_N", "")
                mu = row.get("Mu_Nmm", "")
                pn = row.get("Pn_N", "")
                mn = row.get("Mn_Nmm", "")

                print(
                    f"- 杆件 {member_id} | {member_type} | {profile} | "
                    f"Status={status}"
                )
                print(
                    f"  问题位置: Element={worst_element}, "
                    f"Segment={segment_id}, "
                    f"Segment_Local_Xi={segment_xi}, "
                    f"Element_Mid_Xi={element_xi}"
                )
                print(
                    f"  控制验算: Ratio={interaction}, "
                    f"Formula={formula}, "
                    f"LimitState={limit_state}"
                )
                print(
                    f"  内力/承载力: "
                    f"Pu={pu} N, Pn={pn} N, "
                    f"Mu={mu} N·mm, Mn={mn} N·mm"
                )

        print(
            f"[用钢量] "
            f"梁: {beam_mass:.3f} kg | "
            f"柱: {column_mass:.3f} kg | "
            f"总计: {total_mass:.3f} kg"
        )

        print(
            f"[结构重量] "
            f"梁: {beam_weight:.3f} N | "
            f"柱: {column_weight:.3f} N | "
            f"总计: {total_weight:.3f} N"
        )

        return len(failed_rows) == 0

    def run_abaqus_job(self):
        """
        直接调用 Abaqus CAE，以 noGUI 方式运行生成好的 Abaqus 脚本。

        等价命令：
        abaqus cae noGUI=run_abaqus_model.py

        注意：
        1. 必须先执行 generate_script()
        2. self.output_path 必须已经存在
        3. Abaqus 命令需要已经加入系统环境变量
        """
        if self.output_path is None:
            raise RuntimeError(
                "尚未生成 Abaqus 脚本，请先调用 generate_script()。"
            )

        if not os.path.exists(self.output_path):
            raise FileNotFoundError(
                f"Abaqus 脚本不存在: {self.output_path}"
            )

        work_dir = os.path.dirname(self.output_path)

        cmd_str = f'abaqus cae noGUI="{self.output_path}"'

        process = subprocess.run(
            cmd_str,
            cwd=work_dir,
            shell=True,
            capture_output=True,
            text=True
        )

        stdout = process.stdout or ""
        stderr = process.stderr or ""
        abaqus_error_markers = (
            "Abaqus Error:",
            "cae exited with an error",
            "exited with errors",
            "JOB_ABORTED",
        )
        abaqus_reported_error = any(
            marker in stdout or marker in stderr
            for marker in abaqus_error_markers
        )

        if process.returncode != 0 or abaqus_reported_error:
            print("Abaqus 计算出错，返回码:", process.returncode)
            if stdout:
                print("stdout:", stdout)
            if stderr:
                print("stderr:", stderr)

            replay_error = read_replay_error(work_dir)
            if replay_error:
                print("Abaqus replay error:")
                print(replay_error)
            return False

        print(
            f"[计算完成] "
            f"frame_{self.column_index}_{self.beam_index}"
        )

        strength_ok = self.check_member_strength_results()

        return strength_ok


if __name__ == "__main__":
    generator = AbaqusScriptGenerator(
        beam_index=14,
        column_index=5
    )

    script_path = generator.generate_script()

    if script_path is not None:
        generator.run_abaqus_job()
