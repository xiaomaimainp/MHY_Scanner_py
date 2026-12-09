import sys
import os
import subprocess
import traceback

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from ui.main_window import MainWindow
from core.logger import main_log, error, always_log, session_id
from utils.update import VERSION


def main():
    """主函数"""
    # 必须在 QApplication 实例化之前设置，否则后续动态导入 QtWebEngineWidgets 会失败
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

    # 启用高DPI支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)

    # 加载 Qt 中文翻译（汉化系统对话框：字体选择、文件对话框等）
    from PyQt6.QtCore import QTranslator, QLocale, QLibraryInfo
    translator = QTranslator()
    trans_path = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if translator.load(QLocale.system(), "qtbase", "_", trans_path):
        app.installTranslator(translator)
    translator2 = QTranslator()
    if translator2.load(QLocale.system(), "qt", "_", trans_path):
        app.installTranslator(translator2)

    # 设置应用信息
    app.setApplicationName("MHY_Scanner")
    app.setApplicationVersion(VERSION)
    app.setOrganizationName("MHY")

    # 设置全局字体
    font = QFont("Microsoft YaHei", 10)
    app.setFont(font)

    # 创建并显示主窗口
    window = MainWindow()
    window.show()

    # 运行应用
    always_log(
        f"程序启动完成, session={session_id()}, version={VERSION}, "
        f"window={window.width()}x{window.height()}",
        tag="App",
    )
    exit_code = app.exec()
    always_log(f"程序退出, session={session_id()}, exit_code={exit_code}", tag="App")

    # 检查是否需要重启
    if window.should_restart:
        main_log("正在重启程序...")
        restart_program()
    sys.exit(exit_code)

def restart_program():
    """重启程序：用 Python 解释器重新运行 main.py"""
    python = sys.executable
    script = os.path.abspath(__file__)
    try:
        subprocess.Popen([python, script], cwd=os.path.dirname(script))
        main_log("已重启程序")
    except Exception as e:
        error(f"重启失败: {e}\n{traceback.format_exc()}")

if __name__ == "__main__":
    main()
