from __future__ import annotations  # noqa: D100

import contextlib
import gc
import inspect
import logging
import os
import os.path as op
import platform
import re
import sys
import threading
import time
import warnings
import weakref

import numpy as np
import pytest
from pytestqt.exceptions import TimeoutError as QtBotTimeoutError
import pyvista
from pyvista.plotting import Renderer
from pyvista.plotting.utilities.gl_checks import check_depth_peeling
from qtpy import API_NAME
from qtpy import QtCore
from qtpy.QtCore import QEvent
from qtpy.QtCore import QMimeData
from qtpy.QtCore import QPoint
from qtpy.QtCore import QPointF
from qtpy.QtCore import Qt
from qtpy.QtCore import QUrl
from qtpy.QtGui import QDragEnterEvent
from qtpy.QtGui import QDropEvent
from qtpy.QtGui import QKeyEvent
from qtpy.QtGui import QOpenGLContext
from qtpy.QtWidgets import QAction
from qtpy.QtWidgets import QCheckBox
from qtpy.QtWidgets import QDoubleSpinBox
from qtpy.QtWidgets import QFrame
from qtpy.QtWidgets import QGestureEvent
from qtpy.QtWidgets import QMainWindow
from qtpy.QtWidgets import QMenuBar
from qtpy.QtWidgets import QPinchGesture
from qtpy.QtWidgets import QStackedWidget
from qtpy.QtWidgets import QTabWidget
from qtpy.QtWidgets import QToolBar
from qtpy.QtWidgets import QTreeWidget
from qtpy.QtWidgets import QVBoxLayout

from pyvistaqt._vtk import vtkRenderer
from pyvistaqt.plotting import _HAS_TRAME_COMPONENT
from pyvistaqt.plotting import LOG
from pyvistaqt.plotting import global_theme
from pyvistaqt.rwi import QOpenGLWidget

try:
    from pyvista.plotting.utilities import Scraper
except ImportError:  # PV < 0.40
    from pyvista.utilities import Scraper

import pyvistaqt
from pyvistaqt import BackgroundPlotter
from pyvistaqt import MainWindow
from pyvistaqt import MultiPlotter
from pyvistaqt import QtInteractor
from pyvistaqt.dialog import FileDialog
from pyvistaqt.editor import Editor
from pyvistaqt.plotting import Counter
from pyvistaqt.plotting import QTimer
from pyvistaqt.plotting import QVTKRenderWindowInteractor
from pyvistaqt.plotting import _ndarray_to_qpixmap
from pyvistaqt.plotting import resample_image
from pyvistaqt.utils import _TERMINAL_OUTPUT_GUARDS
from pyvistaqt.utils import _check_type
from pyvistaqt.utils import _create_menu_bar
from pyvistaqt.utils import _declared_gl_backend
from pyvistaqt.utils import _gl_backend_for
from pyvistaqt.utils import _setup_application
from pyvistaqt.utils import _setup_terminal_output_fix
from pyvistaqt.utils import _TerminalOpostGuard


class TstWindow(MainWindow):  # noqa: D101
    def __init__(self, parent=None, show=True, off_screen=True) -> None:  # noqa: FBT002, D107
        MainWindow.__init__(self, parent)

        self.frame = QFrame()
        vlayout = QVBoxLayout()
        self.vtk_widget = QtInteractor(
            parent=self.frame,
            off_screen=off_screen,
            stereo=False,
        )
        vlayout.addWidget(self.vtk_widget.interactor)

        self.frame.setLayout(vlayout)
        self.setCentralWidget(self.frame)

        mainMenu = _create_menu_bar(parent=self)  # noqa: N806

        fileMenu = mainMenu.addMenu("File")  # noqa: N806
        self.exit_action = QAction("Exit", self)
        self.exit_action.setShortcut("Ctrl+Q")
        self.exit_action.triggered.connect(self.close)
        fileMenu.addAction(self.exit_action)

        meshMenu = mainMenu.addMenu("Mesh")  # noqa: N806
        self.add_sphere_action = QAction("Add Sphere", self)
        self.exit_action.setShortcut("Ctrl+A")
        self.add_sphere_action.triggered.connect(self.add_sphere)
        meshMenu.addAction(self.add_sphere_action)

        self.signal_close.connect(self.vtk_widget.close)

        if show:
            self.show()

    def add_sphere(self) -> None:  # noqa: D102
        sphere = pyvista.Sphere(phi_resolution=6, theta_resolution=6)
        self.vtk_widget.add_mesh(sphere)
        self.vtk_widget.reset_camera()


def test_create_menu_bar(qtbot) -> None:  # noqa: D103
    menu_bar = _create_menu_bar(parent=None)
    qtbot.addWidget(menu_bar)


def test_setup_application(qapp) -> None:  # noqa: D103
    _setup_application(qapp)


def test_setup_terminal_output_fix_noop_when_not_interactive(qapp) -> None:
    """The terminal fix must not install itself outside an interactive REPL."""
    # pytest is not run with ``python -i``, so neither ``sys.ps1`` nor the
    # interactive flag is set and the guard must be a no-op.
    assert not hasattr(sys, "ps1")
    assert not sys.flags.interactive
    before = len(_TERMINAL_OUTPUT_GUARDS)
    _setup_terminal_output_fix(qapp)
    assert len(_TERMINAL_OUTPUT_GUARDS) == before


def test_terminal_opost_guard(monkeypatch) -> None:
    """The guard restores OPOST while events run, then hands the tty back raw."""
    termios = pytest.importorskip("termios")

    # A terminal in raw mode: output post-processing (index 1 == oflag) cleared.
    state = [[0, 0, 0, 0, 0, 0, []]]

    def fake_tcgetattr(_fd: int) -> list:
        return list(state[0])

    def fake_tcsetattr(_fd: int, _when: int, attrs: list) -> None:
        state[0] = list(attrs)

    monkeypatch.setattr(termios, "tcgetattr", fake_tcgetattr)
    monkeypatch.setattr(termios, "tcsetattr", fake_tcsetattr)

    guard = _TerminalOpostGuard(fd=1)
    guard.enable()
    assert state[0][1] & termios.OPOST  # post-processing turned back on
    assert state[0][1] & termios.ONLCR
    guard.restore()
    assert not state[0][1] & termios.OPOST  # handed back exactly as it was

    # ``enable`` is a no-op when the terminal is already sane.
    state[0][1] = termios.OPOST | termios.ONLCR
    guard.enable()
    guard.restore()  # nothing saved -> no change
    assert state[0][1] == termios.OPOST | termios.ONLCR


def test_file_dialog(tmpdir, qtbot) -> None:  # noqa: D103
    dialog = FileDialog(
        filefilter=None,
        directory=False,
        save_mode=False,
        show=False,
    )
    qtbot.addWidget(dialog)

    dialog.emit_accepted()  # test no result

    p = tmpdir.mkdir("tmp").join("foo.png")
    p.write("foo")
    assert os.path.isfile(p)  # noqa: PTH113

    filename = str(p)
    dialog.selectFile(filename)

    # show the dialog
    assert not dialog.isVisible()
    with wait_exposed(qtbot, dialog):
        dialog.show()
    assert dialog.isVisible()

    # synchronise signal and callback
    with qtbot.wait_signals([dialog.dlg_accepted], timeout=1000):
        dialog.accept()
    assert not dialog.isVisible()  # dialog is closed after accept()


def test_check_type() -> None:  # noqa: D103
    with pytest.raises(TypeError, match="Expected type"):
        _check_type(0, "foo", [str])
    _check_type(0, "foo", [int, float])
    _check_type("foo", "foo", [str])


@pytest.fixture
def debug_log_level():  # noqa: ANN201
    """Set the log level to debug for a test."""
    old_level = LOG.level
    LOG.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        LOG.setLevel(old_level)


# Preserve shim in case things break again, see
# https://github.com/pyvista/pyvistaqt/pull/810
BAD_INTERACTION = False

_NO_GL: bool | None = None


def _no_gl() -> bool:
    """
    Return True where Qt cannot provide a GL context at all.

    On macOS >= 26 with Qt >= 6.10 the Apple software renderer is refused
    outright (QOpenGLWidget is unsupported; see rwi.py invariant #7), so there
    is no context for tests that need one to inspect. Detect it the same way
    ``test_report_capabilities_unrealized`` does and cache it.
    """
    global _NO_GL  # noqa: PLW0603
    if _NO_GL is None:
        from qtpy.QtGui import QOpenGLContext  # noqa: PLC0415

        _NO_GL = not QOpenGLContext().create()
    return _NO_GL


@contextlib.contextmanager
def wait_exposed(qtbot, widget, **kwargs):  # type: ignore[no-untyped-def]  # noqa: ANN201,ANN003
    """
    Wrap qtbot.wait_exposed, tolerating slow compositing.

    pytest-qt defaults to 5 s, which is not enough on a loaded CI VM driving
    software GL: ``test_background_plotter_export_files[True]`` intermittently
    timed out waiting for its FileDialog on macOS arm64 while the very same
    wait passed in the ``[False]`` parametrization and in two other dialog
    tests of the same run. Exposure does happen there, just late, so wait
    longer rather than skip -- this costs nothing when the window maps
    promptly.
    """
    if BAD_INTERACTION or _no_gl():
        yield
        return
    kwargs.setdefault("timeout", 30_000)
    try:
        with qtbot.wait_exposed(widget, **kwargs):
            yield
    except QtBotTimeoutError:
        # The window servers on the macOS CI VMs sometimes never expose a window at all;
        # tests that need pixels render synchronously and read the buffer, so keep going.
        if sys.platform != "darwin":
            raise
        print(f"Never exposed: {widget}")


def test_mouse_interactions(qtbot, debug_log_level) -> None:  # noqa: D103,ARG001
    plotter = BackgroundPlotter()
    window = plotter.app_window
    interactor = plotter.interactor
    qtbot.addWidget(window)
    point = QPoint(0, 0)
    if not BAD_INTERACTION:
        qtbot.mouseMove(interactor, point)
        qtbot.mouseClick(interactor, QtCore.Qt.MouseButton.LeftButton)
    plotter.close()


def test_ipython(qapp) -> None:  # noqa: ARG001, D103
    IPython = pytest.importorskip("IPython")  # noqa: N806
    cmd = "from pyvistaqt import BackgroundPlotter as Plotter;p = Plotter(show=False, off_screen=False); p.close(); del p; exit()"
    IPython.start_ipython(argv=["-c", cmd])


class SuperWindow(MainWindow):  # noqa: D101
    pass


def test_report_capabilities_unrealized(qtbot) -> None:
    """GPU queries must work on a never-shown plotter (as MNE's _is_osmesa does)."""
    from qtpy.QtGui import QOpenGLContext  # noqa: PLC0415

    if not QOpenGLContext().create():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(show=False, off_screen=False)
    qtbot.addWidget(plotter.app_window)
    caps = plotter.render_window.ReportCapabilities()
    assert "OpenGL" in caps
    plotter.close()


def _delete_qt_object(obj) -> None:
    """Delete the C++ object behind a Python-owned wrapper, as the binding can."""
    if API_NAME.startswith("PySide"):
        shiboken = pytest.importorskip(API_NAME.replace("PySide", "shiboken"))
        shiboken.delete(obj)
    else:
        sip = pytest.importorskip(f"{API_NAME}.sip")
        sip.delete(obj)


@pytest.mark.parametrize("which", ["context", "surface"])
def test_close_after_fallback_deleted(qtbot, qapp, capsys, which) -> None:
    """
    Closing must not use a fallback context the binding already deleted (gh-881).

    Re-adding axes on a never-shown interactor makes VTK call MakeCurrent,
    which creates the offscreen fallback context. Both it and its surface are
    parentless Python-owned objects, and PySide deletes those at interpreter
    exit, in no particular order relative to the parent window whose
    deletion then closes the interactor.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    window = QMainWindow()
    qtbot.addWidget(window)
    plotter = QtInteractor(window)
    plotter.add_axes()
    plotter.add_axes()
    fallback = plotter.interactor._fallback  # noqa: SLF001
    assert fallback is not None, "add_axes no longer creates the fallback context"
    if QOpenGLContext.currentContext() is fallback[0]:
        fallback[0].doneCurrent()
    _delete_qt_object(fallback[0 if which == "context" else 1])
    del fallback
    capsys.readouterr()  # drop anything printed during setup

    window.close()
    plotter.close()
    qapp.processEvents()

    err = capsys.readouterr().err
    assert "already deleted" not in err, err
    assert "Traceback" not in err, err
    assert plotter.interactor._fallback is None  # noqa: SLF001


def test_screenshot_unrealized(qtbot) -> None:
    """
    ``image`` must render at the requested size on a never-shown plotter.

    The old native-window interactor created its GL context (at the requested
    size) on demand, so rendering APIs worked before the window was ever
    shown; MNE relies on this. The FBO widget has no context until it paints
    and only learns its size in ``resizeGL``, so this needs the widget to be
    realized offscreen *and* the size seeded into VTK first -- two separate
    regressions that MNE, not pyvistaqt, caught.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    size = (300, 300)
    plotter = BackgroundPlotter(show=False, off_screen=False, window_size=size)
    qtbot.addWidget(plotter.app_window)
    plotter.set_background("black")
    plotter.add_mesh(pyvista.Sphere(), color="white")
    assert plotter.interactor._ctx is None, "widget was realized before we asked"  # noqa: SLF001

    img = np.array(plotter.image)  # must not raise, nor come back empty/0x0

    dpr = plotter.interactor.devicePixelRatioF()
    assert img.shape == (round(size[1] * dpr), round(size[0] * dpr), 3)
    assert 0.0 < img.any(-1).mean() < 1.0  # the sphere actually rendered
    plotter.close()


def test_interactor_window_size_unrealized(qtbot) -> None:
    """A never-shown ``QtInteractor`` renders at its requested ``window_size``."""
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    frame = QFrame()
    qtbot.addWidget(frame)
    layout = QVBoxLayout(frame)
    plotter = QtInteractor(frame)
    layout.addWidget(plotter)
    plotter.window_size = (500, 400)
    assert plotter.screenshot(return_img=True).shape[:2] == (400, 500)
    plotter.close()


def test_window_size(qtbot, plotting) -> None:  # noqa: ARG001
    """``window_size`` is the render area, accepts a list, and follows resizes."""
    plotter = BackgroundPlotter(show=False, off_screen=False, window_size=[500, 400])
    qtbot.addWidget(plotter.app_window)
    assert plotter.window_size == (500, 400)
    # the window is larger than the render area: menu bar, toolbars, margins
    window = plotter.app_window
    extra_w, extra_h = window.width() - 500, window.height() - 400
    assert extra_w > 0
    assert extra_h > 0
    # resizing the (hidden) window changes the render area by the same amount
    window.resize(600 + extra_w, 450 + extra_h)
    assert plotter.window_size == (600, 450)
    plotter.window_size = [550, 420]
    assert plotter.window_size == (550, 420)
    assert (window.width(), window.height()) == (550 + extra_w, 420 + extra_h)
    plotter.close()


@pytest.mark.parametrize("chrome", [True, False])
def test_window_size_matches_screenshot(qtbot, plotting, chrome) -> None:  # noqa: ARG001
    """The rendered image has the requested ``window_size`` (see #64)."""
    # Wide enough for the window's minimum width, which the toolbars and menu bar
    # set and which varies with platform fonts, and short enough to fit on a small
    # screen: macOS limits windows to it, and CI's scale factor of 2 halves it.
    plotter = BackgroundPlotter(show=False, off_screen=False, window_size=(400, 200), toolbar=chrome, menu_bar=chrome, update_app_icon=False)
    qtbot.addWidget(plotter.app_window)
    plotter.add_mesh(pyvista.Sphere())

    def shape(width: int, height: int) -> tuple[int, int]:
        # screenshots are in device pixels
        dpr = plotter.devicePixelRatioF()
        return round(height * dpr), round(width * dpr)

    assert plotter.window_size == (400, 200)
    assert plotter.screenshot(return_img=True).shape[:2] == shape(400, 200)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    assert plotter.window_size == (400, 200)
    assert (plotter.width(), plotter.height()) == (400, 200)
    assert plotter.screenshot(return_img=True).shape[:2] == shape(400, 200)
    assert (plotter.renderer.width, plotter.renderer.height) == (400, 200)
    # changing the size while shown, and screenshot(window_size=...)
    plotter.window_size = (360, 180)
    assert plotter.window_size == (360, 180)
    assert plotter.screenshot(return_img=True).shape[:2] == shape(360, 180)
    img = plotter.screenshot(return_img=True, window_size=(320, 160))
    assert img.shape[:2] == shape(320, 160)
    assert plotter.window_size == (360, 180)
    plotter.close()


@pytest.mark.parametrize("size", [10, 400, 401, 799, 800, 1024, 1200])
def test_resample_image(size) -> None:
    """``resample_image`` keeps the last row/column and fits non-divisible sizes."""
    arr = np.full((size, size, 3), 255, dtype=np.uint8)
    img = resample_image(arr)
    max_size = min(400, size)
    assert img.shape == (max_size, max_size, 3)
    stride = int(np.ceil(size / max_size))
    n = len(range(0, size, stride))
    lo = (max_size - n) // 2
    covered = img[lo : lo + n, lo : lo + n]
    assert (covered == 255).all()
    # the sampled image is centered, everything else is padding
    assert (img == 255).sum() == covered.size
    if n == max_size:  # fully covered: no black last row/column
        assert (img[-1] == 255).all()
        assert (img[:, -1] == 255).all()


@pytest.mark.parametrize("n_channels", [3, 4])
def test_ndarray_to_qpixmap(qapp, n_channels) -> None:  # noqa: ARG001
    """Odd-width RGB(A) arrays must not be skewed (bytesPerLine)."""
    img = np.zeros((5, 5, n_channels), dtype=np.uint8)
    img[..., 0] = 255  # red
    img[1, 3, :3] = (0, 255, 0)  # one green pixel at row 1, column 3
    if n_channels == 4:
        img[..., 3] = 255
        img[4, 4, 3] = 0  # one fully transparent pixel
    image = _ndarray_to_qpixmap(img).toImage()
    assert (image.width(), image.height()) == (5, 5)
    for row in range(5):
        for col in range(5):
            color = image.pixelColor(col, row)
            if n_channels == 4 and (row, col) == (4, 4):
                assert color.alpha() == 0
                continue
            expected = (0, 255, 0) if (row, col) == (1, 3) else (255, 0, 0)
            assert (color.red(), color.green(), color.blue(), color.alpha()) == (*expected, 255), (row, col)


def test_close_removes_vtk_observers(qtbot) -> None:
    """
    ``close`` must drop VTK's C++-side references to our bound methods.

    VTK holds a strong reference to each observer, which pins the widget
    invisibly to Python's GC for as long as the render window lives.
    """
    plotter = BackgroundPlotter(show=False, off_screen=False)
    qtbot.addWidget(plotter.app_window)
    render_window = plotter.render_window  # close() drops the plotter's own reference
    assert render_window.HasObserver("WindowMakeCurrentEvent")
    plotter.close()
    for event in ("WindowMakeCurrentEvent", "WindowIsCurrentEvent", "WindowFrameEvent"):
        assert not render_window.HasObserver(event), event


@pytest.mark.parametrize(
    ("vtk_cursor", "shape"),
    [
        (0, "ArrowCursor"),  # VTK_CURSOR_DEFAULT
        (1, "ArrowCursor"),  # VTK_CURSOR_ARROW
        (2, "SizeBDiagCursor"),  # VTK_CURSOR_SIZENE
        (3, "SizeFDiagCursor"),  # VTK_CURSOR_SIZENWSE
        (4, "SizeBDiagCursor"),  # VTK_CURSOR_SIZESW
        (5, "SizeFDiagCursor"),  # VTK_CURSOR_SIZESE
        (6, "SizeVerCursor"),  # VTK_CURSOR_SIZENS
        (7, "SizeHorCursor"),  # VTK_CURSOR_SIZEWE
        (8, "SizeAllCursor"),  # VTK_CURSOR_SIZEALL
        (9, "PointingHandCursor"),  # VTK_CURSOR_HAND
        (10, "CrossCursor"),  # VTK_CURSOR_CROSSHAIR
        (11, "ArrowCursor"),  # VTK_CURSOR_CUSTOM (not mapped)
        # added in VTK 0d041db6 (VTK_CURSOR_* 12-15); older VTKs store the int all the same
        (12, "IBeamCursor"),  # VTK_CURSOR_IBEAM
        (13, "WaitCursor"),  # VTK_CURSOR_WAIT
        (14, "BusyCursor"),  # VTK_CURSOR_PROGRESS
        (15, "ForbiddenCursor"),  # VTK_CURSOR_NOTALLOWED
    ],
)
def test_cursor_map(qtbot, vtk_cursor, shape) -> None:
    """VTK cursors set on the render window become the matching Qt cursor."""
    plotter = QtInteractor(off_screen=True)
    qtbot.addWidget(plotter)
    expected = getattr(Qt.CursorShape, shape)
    # VTK fires CursorChangedEvent only on a change, so first move away from vtk_cursor.
    other = 10 if vtk_cursor == 9 else 9
    plotter.render_window.SetCurrentCursor(other)
    qtbot.waitUntil(lambda: plotter.cursor().shape() == plotter._CURSOR_MAP[other])  # noqa: SLF001
    # Start from a Qt cursor that differs, so the CursorChangedEvent path is seen to act.
    plotter.setCursor(Qt.CursorShape.BlankCursor)
    plotter.render_window.SetCurrentCursor(vtk_cursor)
    qtbot.waitUntil(lambda: plotter.cursor().shape() == expected)
    plotter.close()


@pytest.mark.parametrize(
    ("key", "key_sym"),
    [
        ("Key_PageUp", "Prior"),
        ("Key_PageDown", "Next"),
        ("Key_Clear", "Clear"),
        ("Key_Select", "Select"),
        ("Key_Execute", "Execute"),
        ("Key_Bar", "bar"),
        ("Key_Home", "Home"),
        ("Key_F1", "F1"),
    ],
)
def test_key_sym(qtbot, key, key_sym) -> None:
    """Qt keys without text map to VTK keysyms."""
    plotter = QtInteractor(off_screen=True)
    qtbot.addWidget(plotter)
    event = QKeyEvent(QEvent.Type.KeyPress, getattr(Qt.Key, key), Qt.KeyboardModifier.NoModifier)
    assert event.text() == ""
    plotter.keyPressEvent(event)
    assert plotter._Iren.GetKeySym() == key_sym  # noqa: SLF001
    plotter.close()


def test_lazy_plotter_component(qtbot, monkeypatch) -> None:
    """Pending ``pyvista.plotter_components`` entry points resolve on first access."""
    registry = pytest.importorskip("pyvista.plotting.component_registry")
    monkeypatch.setattr(registry, "_ensure_entry_points", lambda: None)
    monkeypatch.setitem(registry._pending_components, "pvqt_lazy_component", "fake_plugin")  # noqa: SLF001
    plotter = QtInteractor(off_screen=True)
    qtbot.addWidget(plotter)
    monkeypatch.setattr(
        registry,
        "import_module",
        lambda _name: monkeypatch.setattr(QtInteractor, "pvqt_lazy_component", "loaded", raising=False),
    )
    assert plotter.pvqt_lazy_component == "loaded"
    with pytest.raises(AttributeError):
        _ = plotter.pvqt_missing_component
    plotter.close()


def test_render_window_no_deprecation_warning(qtbot) -> None:
    """Setting up and closing a ``QtInteractor`` must not use the deprecated ``ren_win``."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", pyvista.PyVistaDeprecationWarning)
        plotter = QtInteractor(off_screen=True)
        qtbot.addWidget(plotter)
        assert plotter.render_window is plotter.GetRenderWindow()
        plotter.close()
    assert plotter.render_window is None


def test_default_surface_format(qtbot) -> None:
    """
    The GL format must be installed process-wide (rwi.py invariant 2).

    A per-widget ``setFormat`` makes the widget's context incompatible with
    its top-level window's share context on Wayland and the widget silently
    composites black, so the format has to land on ``setDefaultFormat``.
    """
    from qtpy.QtGui import QSurfaceFormat  # noqa: PLC0415

    plotter = BackgroundPlotter(show=False, off_screen=False)
    qtbot.addWidget(plotter.app_window)
    fmt = QSurfaceFormat.defaultFormat()
    assert (fmt.majorVersion(), fmt.minorVersion()) >= (3, 2)
    assert fmt.profile() == QSurfaceFormat.OpenGLContextProfile.CoreProfile
    assert fmt.renderableType() == QSurfaceFormat.RenderableType.OpenGL
    plotter.close()


def test_default_surface_format_respects_application(qtbot) -> None:
    """Our format replaces an unsuitable default but not a suitable one the application chose."""
    from qtpy.QtGui import QSurfaceFormat  # noqa: PLC0415

    from pyvistaqt.rwi import _default_format  # noqa: PLC0415
    from pyvistaqt.rwi import _is_suitable_format  # noqa: PLC0415

    # Earlier tests have already installed our format, so start from what a
    # fresh application reports, and restore whatever was there afterward.
    previous = QSurfaceFormat.defaultFormat()
    try:
        QSurfaceFormat.setDefaultFormat(QSurfaceFormat())
        assert not _is_suitable_format(QSurfaceFormat.defaultFormat())
        plotter = QtInteractor(off_screen=True)
        qtbot.addWidget(plotter)
        plotter.close()
        assert QSurfaceFormat.defaultFormat() == _default_format()

        app_format = QSurfaceFormat()
        app_format.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
        app_format.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        app_format.setVersion(4, 1)
        app_format.setSamples(2)
        QSurfaceFormat.setDefaultFormat(app_format)
        plotter = QtInteractor(off_screen=True)
        qtbot.addWidget(plotter)
        plotter.close()
        fmt = QSurfaceFormat.defaultFormat()
        assert fmt == app_format
        assert fmt.samples() == 2
    finally:
        QSurfaceFormat.setDefaultFormat(previous)


def test_stereo_warns(qtbot) -> None:
    """Quad-buffer stereo is not available in the FBO widget, so asking for it warns."""
    with pytest.warns(UserWarning, match="stereo is not supported"):
        plotter = QtInteractor(off_screen=True, stereo=True)
    qtbot.addWidget(plotter)
    plotter.close()


def test_wflags(qtbot) -> None:
    """``wflags`` reaches the QOpenGLWidget."""
    plotter = QtInteractor(off_screen=True, wflags=Qt.WindowType.Tool)
    qtbot.addWidget(plotter)
    assert plotter.windowType() == Qt.WindowType.Tool
    plotter.close()


@pytest.mark.parametrize("off_screen", [True, False])
def test_capture_reflects_scene(qtbot, off_screen) -> None:
    """
    Screenshots and movie frames show the scene as it is when they are taken.

    Two things went wrong without the event loop running in between. Where
    ``render`` is deferred to the event loop (macOS), ``screenshot`` read back
    the previous frame; and ``write_frame`` relies on ``update()``, which for
    a Qt widget only schedules a repaint, so every frame of a movie written
    from a loop was the same image. An off-screen plotter also never rendered
    at all, because its interactor is not enabled, and returned garbage.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(show=False, off_screen=off_screen, window_size=(200, 150), auto_update=False, update_app_icon=False)
    qtbot.addWidget(plotter.app_window)
    plotter.set_background("black")
    plotter.add_mesh(pyvista.Sphere(), color="white")

    img = plotter.screenshot()
    assert 0.0 < img.any(-1).mean() < 1.0  # the sphere on its background
    np.testing.assert_array_equal(img[0, 0], [0, 0, 0])
    # and reproducibly, up to the last bit: with multisampling, some Linux GPU
    # drivers (NVIDIA) resolve a few edge pixels one gray level differently
    # from one render of the same scene to the next
    np.testing.assert_allclose(plotter.screenshot().astype(int), img.astype(int), atol=1)

    # render explicitly: before PyVista 0.50, screenshot() does not render
    plotter.renderer.SetBackground(1.0, 0.0, 0.0)
    plotter.render()
    np.testing.assert_array_equal(plotter.screenshot()[0, 0], [255, 0, 0])

    frames = []

    class Writer:
        def append_data(self, frame) -> None:
            frames.append(frame[0, 0].tolist())

        def close(self) -> None:
            pass

    plotter.mwriter = Writer()
    for color in [(0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]:
        plotter.renderer.SetBackground(*color)
        plotter.write_frame()
    assert frames == [[0, 255, 0], [0, 0, 255]]
    plotter.close()


def test_render_renders_once(qtbot, plotting) -> None:  # noqa: ARG001
    """
    A render is shown by blitting it, not by rendering the scene a second time.

    A finished VTK render schedules a paint to put its frame on screen. That
    paint used to render again, so every ``render()`` and every interaction
    cost two VTK renders. Paints with any other cause must still render.
    The unbound ``QOpenGLWidget.grabFramebuffer(plotter)`` paints
    synchronously like a paint from the event loop, without the override
    that marks the frame stale (see ``test_grab_after_render_renders``).
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(off_screen=False, update_app_icon=False, auto_update=False, window_size=(300, 300))
    qtbot.addWidget(plotter.app_window)
    plotter.set_background("black")
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    qtbot.wait(10)  # let pending paints go through
    if plotter._ctx is None:  # noqa: SLF001
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    renders = []
    plotter.renderer.AddObserver("StartEvent", lambda *_: renders.append(1))

    # the paint scheduled by a finished render shows that render's frame
    plotter.renderer.SetBackground(1.0, 0.0, 0.0)
    plotter._render()  # noqa: SLF001
    assert len(renders) == 1
    image = QOpenGLWidget.grabFramebuffer(plotter)  # the scheduled paint
    assert len(renders) == 1
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert (color.red(), color.green(), color.blue()) == (255, 0, 0)

    # Unless a repaint was asked for after the render: Qt merges it with the
    # paint the render scheduled, and it is asked for because the scene
    # changed, so that paint has to render (gh-876).
    renders.clear()
    plotter._render()  # noqa: SLF001
    plotter.renderer.SetBackground(0.0, 1.0, 0.0)
    plotter.update()
    image = QOpenGLWidget.grabFramebuffer(plotter)
    assert len(renders) == 2
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert (color.red(), color.green(), color.blue()) == (0, 255, 0)

    # The scheduled paints do not render again either. The window system can
    # ask for a repaint of its own at any time, which legitimately renders, so
    # allow a few of those: rendering twice per call would give 2 * n_render.
    renders.clear()
    n_render = 10
    for _ in range(n_render):
        plotter.render()
        qtbot.wait(20)
    assert n_render <= len(renders) <= n_render + 3

    # a paint with another cause renders, as the scene may have changed.
    # Wayland delivers no paints to a window that the compositor is not
    # showing (one that opened behind another window, say), so the paint
    # scheduled by the last render can still be pending: flush it first.
    QOpenGLWidget.grabFramebuffer(plotter)
    renders.clear()
    plotter.renderer.SetBackground(0.0, 0.0, 1.0)
    image = QOpenGLWidget.grabFramebuffer(plotter)
    assert len(renders) == 1
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    assert (color.red(), color.green(), color.blue()) == (0, 0, 255)

    # a frame rendered before a resize is not reused at the new size
    renders.clear()
    plotter._render()  # noqa: SLF001
    plotter.app_window.resize(360, 340)
    qtbot.wait(50)
    assert len(renders) >= 2
    plotter.close()


def test_update_after_render_renders(qtbot, plotting) -> None:  # noqa: ARG001
    """
    ``update()`` right after a render shows the scene as it is now (gh-876).

    A finished render schedules a paint that only blits its frame. Qt merges
    an ``update()`` made before the event loop runs into that same paint, and
    an ``update()`` is made because the scene changed, so the merged paint has
    to render. Unlike ``test_render_renders_once``, which paints synchronously,
    this lets the event loop deliver the paint, as an application would.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(off_screen=False, update_app_icon=False, auto_update=False, window_size=(300, 300))
    qtbot.addWidget(plotter.app_window)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    # Qt on Wayland withdraws exposure when the compositor has sent no frame
    # callback for 100 ms, so give it time to do that before looking.
    qtbot.wait(300)
    if plotter._ctx is None:  # noqa: SLF001
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    if not plotter.app_window.windowHandle().isExposed():
        # Seen on a Wayland desktop when the window opens behind another one.
        pytest.skip("the window system is not presenting the window, so it delivers no paints")
    renders = []
    plotter.renderer.AddObserver("StartEvent", lambda *_: renders.append(1))

    plotter._render()  # noqa: SLF001
    assert len(renders) == 1
    plotter.renderer.SetBackground(0.0, 1.0, 0.0)  # the scene changes after that render
    plotter.update()
    qtbot.waitUntil(lambda: len(renders) >= 2, timeout=5000)
    plotter.close()


def _center_rgb(image) -> tuple[int, int, int]:
    """Return the RGB of the center pixel of a QImage."""
    color = image.pixelColor(image.width() // 2, image.height() // 2)
    return (color.red(), color.green(), color.blue())


def _composited(qtlog) -> bool:
    """
    Return whether Qt composites this test's QOpenGLWidgets into their windows.

    Qt refuses composition where it would use the Apple software renderer on
    arm64 macOS >= 26 (rwi invariant 8) and says so on every QOpenGLWidget
    construction. The widget then gets a context from ``resizeEvent`` that
    only works offscreen: ``grab()`` shows the widget background, and Qt
    keeps the context across a move to another window.
    """
    return not any("QOpenGLWidget is not supported" in rec.message for rec in qtlog.records)


def _shown_plotter(qtbot, **kwargs) -> BackgroundPlotter:  # noqa: ANN003
    """Show a BackgroundPlotter and return it, skipping where there is no GL."""
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(off_screen=False, update_app_icon=False, auto_update=False, window_size=(300, 300), **kwargs)
    qtbot.addWidget(plotter.app_window)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    qtbot.wait(10)  # let pending paints go through
    if plotter._ctx is None:  # noqa: SLF001
        plotter.close()
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    return plotter


def test_grab_after_render_renders(qtbot, qtlog, plotting) -> None:  # noqa: ARG001
    """
    Grabbing the widget shows the scene as it is now.

    A grab paints, and with a render's blit pending that paint used to only
    blit, returning the frame from before a later scene change.
    """
    plotter = _shown_plotter(qtbot)
    renders = []
    plotter.renderer.AddObserver("StartEvent", lambda *_: renders.append(1))
    plotter._render()  # noqa: SLF001
    plotter.renderer.SetBackground(1.0, 0.0, 0.0)
    image = plotter.grabFramebuffer()
    assert len(renders) == 2
    assert _center_rgb(image) == (255, 0, 0)

    renders.clear()
    plotter._render()  # noqa: SLF001
    plotter.renderer.SetBackground(0.0, 1.0, 0.0)
    image = plotter.grab().toImage()
    assert len(renders) == 2
    if _composited(qtlog):
        assert _center_rgb(image) == (0, 255, 0)
    plotter.close()


def test_render_fills_widget_at_fractional_scale(qtbot, plotting) -> None:  # noqa: ARG001
    """
    The render covers the whole widget, up to its top row and right column.

    At a fractional scale factor some widget sizes are a half device pixel,
    which Qt rounds up for the widget's framebuffer. The render was rounded
    half to even instead, one pixel short, leaving a black edge (#462). Only a
    fractional scale (``QT_SCALE_FACTOR=1.5``) reaches the half pixels.
    """
    plotter = _shown_plotter(qtbot)
    plotter.set_background("white")
    white = (255, 255, 255)
    for size in range(300, 308):  # covers a half pixel rounded down at x1.25 and x1.5
        plotter.window_size = (size, size)
        # The window took the size, or the half pixels would go untested.
        assert plotter.window_size == (size, size)
        image = QOpenGLWidget.grabFramebuffer(plotter)
        # The cause, which the pixels below only show for a visible background.
        assert tuple(plotter.render_window.GetSize()) == (image.width(), image.height())
        top = image.pixelColor(image.width() // 2, 0)
        right = image.pixelColor(image.width() - 1, image.height() // 2)
        assert (top.red(), top.green(), top.blue()) == white, f"black top row at {size} px"
        assert (right.red(), right.green(), right.blue()) == white, f"black right column at {size} px"
    plotter.close()


def test_subplot_clicks_after_scale_change(qtbot, plotting, monkeypatch) -> None:  # noqa: ARG001
    """
    A click reaches the subplot under it after the device pixel ratio changes.

    On a move to a screen with another scale factor, Qt recreates the widget's
    framebuffer and emits ``resized``, but does not call ``resizeGL``. VTK kept
    its old size while clicks used the new ratio, so they landed in the wrong
    subplot or in none (#241). A test cannot switch screens, so this fakes the
    new ratio and emits the signal.
    """
    plotter = _shown_plotter(qtbot, shape=(2, 2))
    width, height = plotter.width(), plotter.height()
    ratio = 2 * plotter.devicePixelRatioF()
    monkeypatch.setattr(plotter, "devicePixelRatioF", lambda: ratio)
    plotter.resized.emit()
    assert tuple(plotter.render_window.GetSize()) == (round(width * ratio), round(height * ratio))
    iren = plotter.iren.interactor
    for row, col in np.ndindex(2, 2):
        point = QPoint(width * (1 + 2 * col) // 4, height * (1 + 2 * row) // 4)
        qtbot.mouseClick(plotter, QtCore.Qt.MouseButton.LeftButton, pos=point)
        poked = iren.FindPokedRenderer(*iren.GetEventPosition())
        assert poked is plotter.renderers[plotter.renderers.loc_to_index((row, col))], f"click on subplot {row, col}"
    plotter.close()


def test_show_after_render_renders(qtbot, plotting) -> None:  # noqa: ARG001
    """
    Showing a hidden widget shows the scene as it is now.

    A render made while hidden leaves its blit pending, and the scene can
    change before the widget is shown again: the paint on show has to render.
    """
    plotter = _shown_plotter(qtbot)
    renders = []
    plotter.renderer.AddObserver("StartEvent", lambda *_: renders.append(1))
    plotter.app_window.hide()
    plotter._render()  # noqa: SLF001
    plotter.renderer.SetBackground(1.0, 0.0, 0.0)
    plotter.app_window.show()
    # The paint on show is delivered by the window system (if at all, see
    # test_render_renders_once), so paint synchronously instead.
    image = QOpenGLWidget.grabFramebuffer(plotter)
    assert len(renders) >= 2
    assert _center_rgb(image) == (255, 0, 0)
    plotter.close()


def test_new_context_after_render_renders(qtbot, qtlog, plotting) -> None:  # noqa: ARG001
    """
    A widget moved to another top-level window renders in its new GL context.

    Qt destroys the widget's context when the widget changes windows and
    makes a new one on the next show or paint. A render's pending blit refers
    to framebuffers of the old context, and blitting it left the widget black.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    window = QMainWindow()
    qtbot.addWidget(window)
    plotter = QtInteractor(window)
    window.setCentralWidget(plotter)
    window.resize(300, 300)
    with wait_exposed(qtbot, window):
        window.show()
    qtbot.wait(10)  # let pending paints go through
    if plotter._ctx is None:  # noqa: SLF001
        plotter.close()
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    destroyed = []
    plotter._ctx.destroyed.connect(lambda *_: destroyed.append(1))  # noqa: SLF001
    plotter.renderer.SetBackground(1.0, 0.0, 0.0)
    plotter._render()  # noqa: SLF001

    other = QMainWindow()
    qtbot.addWidget(other)
    other.resize(300, 300)
    other.setCentralWidget(plotter)
    other.show()  # creates the new context and paints synchronously
    if _composited(qtlog):
        assert destroyed == [1]
    assert plotter._ctx is not None  # noqa: SLF001
    image = QOpenGLWidget.grabFramebuffer(plotter)
    assert _center_rgb(image) == (255, 0, 0)
    plotter.close()


def test_new_context_keeps_observers(qtbot, qtlog, plotting) -> None:  # noqa: ARG001
    """
    A widget moved to another top-level window keeps working in its new context.

    Destroying the old context tears down VTK's GL resources and observers, as
    if the widget were going away. The widget lives on, so its next context
    needs the observers back: without them no render outside a paint is put
    on screen, and VTK's make-current requests go unanswered.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    window = QMainWindow()
    qtbot.addWidget(window)
    plotter = QtInteractor(window)
    window.setCentralWidget(plotter)
    window.resize(300, 300)
    with wait_exposed(qtbot, window):
        window.show()
    qtbot.wait(10)  # let pending paints go through
    if plotter._ctx is None:  # noqa: SLF001
        plotter.close()
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    n_observers = len(plotter._vtk_observers)  # noqa: SLF001
    destroyed = []
    plotter._ctx.destroyed.connect(lambda *_: destroyed.append(1))  # noqa: SLF001

    # a window that is never shown: only rendering APIs realize the widget
    other = QMainWindow()
    qtbot.addWidget(other)
    other.resize(300, 300)
    other.setCentralWidget(plotter)
    if _composited(qtlog):
        assert destroyed == [1]
    assert (plotter._ctx is None) == bool(destroyed)  # noqa: SLF001
    if not _composited(qtlog) and "render" not in inspect.signature(pyvista.Plotter.screenshot).parameters:
        # Before pyvista#9235 (after 0.49.2), screenshot() reads the last frame
        # without rendering. Here only re-realizing a destroyed context renders.
        plotter.close()
        pytest.skip("screenshot() does not render in this pyvista, and Qt kept the context")
    plotter.renderer.SetBackground(0.0, 0.0, 1.0)
    image = plotter.screenshot(return_img=True)
    assert image[image.shape[0] // 2, image.shape[1] // 2].tolist() == [0, 0, 255]
    ctx = plotter._ctx  # noqa: SLF001
    assert ctx is not None
    assert len(plotter._vtk_observers) == n_observers  # noqa: SLF001

    # VTK's make-current requests are serviced again
    ctx.doneCurrent()
    plotter.render_window.MakeCurrent()
    assert QOpenGLContext.currentContext() is ctx
    assert plotter.render_window.IsCurrent()

    # and a render outside a paint schedules the paint that shows it
    renders = []
    plotter.renderer.AddObserver("StartEvent", lambda *_: renders.append(1))
    plotter.renderer.SetBackground(0.0, 1.0, 0.0)
    plotter._render()  # noqa: SLF001
    assert len(renders) == 1
    assert plotter._frame_fresh  # noqa: SLF001
    image = QOpenGLWidget.grabFramebuffer(plotter)
    assert len(renders) == 1
    assert _center_rgb(image) == (0, 255, 0)
    del ctx
    plotter.close()


@pytest.mark.parametrize(
    "first",
    [
        "window",
        # Not fixed: the parent is then a widget of Qt's own that Python holds
        # no reference to, so it cannot be found again to be disconnected and
        # deleting the tab widget still closes a widget that moved out of it.
        # Connecting a plain function instead (fa498ca) segfaulted with PyQt5.
        pytest.param("tabs", marks=pytest.mark.xfail(reason="parent without a Python reference is not unfollowed", strict=True)),
    ],
)
def test_moved_widget_closes_with_new_parent(qtbot, first) -> None:
    """
    A widget moved to another window closes with that window, not the old one.

    The widget closes when its parent is destroyed (Qt deletes children
    without closing them). That used to follow only the constructor's parent:
    deleting the old window tore down the moved widget, and deleting the new
    one leaked it, pinned by VTK's observers.
    """
    if first == "window":
        window = QMainWindow()
        plotter = QtInteractor(window)
        window.setCentralWidget(plotter)
    else:
        window = QTabWidget()
        plotter = QtInteractor()
        window.addTab(plotter, "tab")
    other = QMainWindow()
    other.setCentralWidget(plotter)
    window.deleteLater()
    del window
    qtbot.wait(10)
    assert plotter.render_window is not None
    plotter.render_timer.stop()  # raises if the timer was deleted with the old window
    render_window = plotter.render_window
    ref = weakref.ref(plotter)
    other.deleteLater()
    del plotter, other
    for _ in range(3):
        qtbot.wait(10)
        gc.collect()
    assert not render_window.HasObserver("WindowMakeCurrentEvent")
    assert ref() is None


def test_render_returns_none_and_renders(qtbot, plotting, monkeypatch) -> None:  # noqa: ARG001
    """
    ``render`` returns None everywhere and the scene is rendered on the GUI thread.

    On macOS the render is deferred to the event loop (rendering synchronously
    from inside VTK callbacks segfaulted there), without spawning a thread.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    plotter = BackgroundPlotter(off_screen=False, update_app_icon=False, auto_update=False)
    qtbot.addWidget(plotter.app_window)
    plotter.add_mesh(pyvista.Sphere())
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    qtbot.wait(10)  # let pending paints go through

    # The slot calls BasePlotter.render, which renders the render window.
    from pyvistaqt import plotting as plotting_module  # noqa: PLC0415

    base_render = plotting_module.BasePlotter.render
    calls: list[bool] = []

    def counting_render(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(threading.current_thread() is threading.main_thread())
        return base_render(self, *args, **kwargs)

    monkeypatch.setattr(plotting_module.BasePlotter, "render", counting_render)
    render_window = plotter.render_window
    ends: list[bool] = []
    tag = render_window.AddObserver("EndEvent", lambda *_: ends.append(True))
    threads_before = threading.active_count()
    try:
        assert plotter.render() is None
        assert threading.active_count() <= threads_before  # no thread spawned
        if sys.platform == "darwin":
            assert calls == []  # deferred, not rendered synchronously
        qtbot.waitUntil(lambda: bool(calls) and bool(ends))
    finally:
        render_window.RemoveObserver(tag)
    assert all(calls)  # on the GUI thread
    plotter.close()


def test_close_after_parent_destroyed(qtbot, qapp, capsys) -> None:
    """
    A child interactor must survive its context dying with its parent.

    Deleting the parent window destroys the C++ widget (and its GL context)
    before the parent's ``destroyed`` -> ``close`` connection runs Finalize
    through the make-current observer, so ``aboutToBeDestroyed`` never
    reaches ``_cleanup_context`` and the observer holds a stale wrapper.
    VTK swallows the resulting RuntimeError, printing a traceback, and then
    releases its GL objects against whatever context is current instead.
    """
    if _no_gl():
        pytest.skip("Qt did not provide a GL context (macOS software GL)")
    window = MainWindow()
    frame = QFrame(parent=window)
    layout = QVBoxLayout()
    interactor = QtInteractor(parent=frame)
    layout.addWidget(interactor.interactor)
    frame.setLayout(layout)
    window.setCentralWidget(frame)
    interactor.add_mesh(pyvista.Sphere())
    with wait_exposed(qtbot, window):
        window.show()
    assert interactor._ctx is not None, "widget never got a GL context"  # noqa: SLF001
    weak_interactor = weakref.ref(interactor)
    capsys.readouterr()  # drop anything printed during setup

    # Drop every reference so deleting the window drives the teardown above.
    window.close()
    del window, frame, layout, interactor
    gc.collect()
    qapp.processEvents()

    err = capsys.readouterr().err
    assert "already deleted" not in err, err
    assert "Traceback" not in err, err
    dead = weak_interactor()
    # If it outlived the window, the context must at least be forgotten.
    assert dead is None or dead._ctx is None  # noqa: SLF001
    # The surface too: Qt deleted it, and a wrapper held past that is handed
    # out for whatever Qt allocates at its address next (invariant 7 in rwi).
    surface_dropped = dead is None or dead._surface is None  # noqa: SLF001
    assert surface_dropped, "interactor still holds the deleted Qt surface"


def test_depth_peeling(qtbot) -> None:  # noqa: D103
    plotter = BackgroundPlotter()
    qtbot.addWidget(plotter.app_window)
    assert not plotter.renderer.GetUseDepthPeeling()
    plotter.close()
    global_theme.depth_peeling["enabled"] = True
    plotter = BackgroundPlotter(app_window_class=SuperWindow)
    assert isinstance(plotter.app_window, SuperWindow)
    assert isinstance(plotter.app_window, MainWindow)
    qtbot.addWidget(plotter.app_window)
    assert plotter.renderer.GetUseDepthPeeling()
    plotter.close()
    global_theme.depth_peeling["enabled"] = False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS activation policy")
def test_depth_peeling_probe_keeps_application_regular(qtbot) -> None:
    """
    Probing for depth peeling must not demote this application.

    pyvista answers ``enable_depth_peeling()`` by rendering into a throwaway
    off-screen render window, and on macOS that demotes the process-global
    ``NSApplication`` activation policy away from ``Regular`` so an unbundled
    headless process gets no Dock icon (pyvista#8832). A Qt application is not
    headless: the demotion costs it its Dock icon and menu bar, and the window
    server can stop presenting a window that is already on screen -- drawn
    once and never again, with ``isVisible()`` still ``True``, so nothing ever
    retries the show and only ``hide()``/``show()`` brings it back.

    The policy is what this asserts. The lost window is the symptom worth
    caring about, but it only follows the first ``Regular`` -> ``Accessory``
    transition in a process and not reliably even then, so ``isExposed()``
    is far too weak to hang a test on.
    """
    appkit = pytest.importorskip("AppKit")
    app = appkit.NSApp()
    if app is None:
        pytest.skip("no NSApplication in this process")
    regular = appkit.NSApplicationActivationPolicyRegular
    original = app.activationPolicy()

    plotter = BackgroundPlotter()
    qtbot.addWidget(plotter.app_window)
    try:
        # The policy is sticky and process-global, so an earlier probe in this
        # session may already have demoted it and would mask the assertion
        app.setActivationPolicy_(regular)
        # A warm cache answers without probing at all, and test_depth_peeling
        # warms it; pyvista only began caching in 0.49, hence the getattr
        cache_clear = getattr(check_depth_peeling, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        plotter.enable_depth_peeling()
        assert app.activationPolicy() == regular
    finally:
        app.setActivationPolicy_(original)
        plotter.close()


@pytest.mark.skipif(
    platform.system() == "Windows" and API_NAME in ("PySide6", "PyQt6"),
    reason="Can be in offscreen mode on Windows",
)
def test_off_screen(qtbot) -> None:  # noqa: D103
    plotter = BackgroundPlotter(off_screen=False)
    qtbot.addWidget(plotter.app_window)
    assert not plotter.render_window.GetOffScreenRendering()
    plotter.close()
    plotter = BackgroundPlotter(off_screen=True)
    qtbot.addWidget(plotter.app_window)
    assert plotter.render_window.GetOffScreenRendering()
    plotter.close()


def test_smoothing(qtbot) -> None:  # noqa: D103
    plotter = BackgroundPlotter()
    qtbot.addWidget(plotter.app_window)
    assert not plotter.render_window.GetPolygonSmoothing()
    assert not plotter.render_window.GetLineSmoothing()
    assert not plotter.render_window.GetPointSmoothing()
    plotter.close()
    plotter = BackgroundPlotter(
        polygon_smoothing=True,
        line_smoothing=True,
        point_smoothing=True,
    )
    qtbot.addWidget(plotter.app_window)
    assert plotter.render_window.GetPolygonSmoothing()
    assert plotter.render_window.GetLineSmoothing()
    assert plotter.render_window.GetPointSmoothing()
    plotter.close()


def test_counter(qtbot) -> None:  # noqa: D103
    with pytest.raises(TypeError, match="type of"):
        Counter(count=0.5)
    with pytest.raises(ValueError, match="strictly positive"):
        Counter(count=-1)

    counter = Counter(count=1)
    assert counter.count == 1
    with qtbot.wait_signals([counter.signal_finished], timeout=1000):
        counter.decrease()
    assert counter.count == 0


@pytest.mark.parametrize("border", [True, False])
def test_subplot_gc(border) -> None:  # noqa: D103
    plotter = BackgroundPlotter(shape=(2, 1), update_app_icon=False, border=border)
    plotter.close()  # TODO: Should automatically close but need it on macOS + PySide6!  # noqa: FIX002, TD002, TD003


def test_editor(qtbot, plotting) -> None:  # noqa: ARG001, D103
    print("test editor=False")
    plotter = BackgroundPlotter(editor=False, off_screen=False)
    assert plotter.editor is None
    plotter.close()

    print("test editor closing")
    plotter = BackgroundPlotter(editor=True, off_screen=False)
    assert_hasattr(plotter, "editor", Editor)
    editor = plotter.editor
    assert not editor.isVisible()
    with wait_exposed(qtbot, editor):
        editor.toggle()
    assert editor.isVisible()
    print("editor close")
    editor.close()
    assert not editor.isVisible()
    print("plotter close")
    plotter.close()

    print("editor=True by default")
    plotter = BackgroundPlotter(shape=(2, 1), off_screen=False)
    editor = plotter.editor
    with wait_exposed(qtbot, editor):
        editor.toggle()

    print("add at least an actor")
    plotter.subplot(0, 0)
    pd = pyvista.Sphere()
    actor = plotter.add_mesh(pd)
    plotter.subplot(1, 0)
    plotter.show_axes()

    assert_hasattr(editor, "tree_widget", QTreeWidget)
    tree_widget = editor.tree_widget
    top_item = tree_widget.topLevelItem(0)  # any renderer will do
    assert top_item is not None

    print("simulate selection")
    with qtbot.wait_signals([tree_widget.itemSelectionChanged], timeout=2000):
        top_item.setSelected(True)

    print("toggle all the renderer-associated checkboxes twice")
    # to ensure that slots are called for True and False
    assert_hasattr(editor, "stacked_widget", QStackedWidget)
    stacked_widget = editor.stacked_widget
    page_idx = top_item.data(0, Qt.ItemDataRole.UserRole)
    page_widget = stacked_widget.widget(page_idx)
    page_layout = page_widget.layout()
    number_of_widgets = page_layout.count()
    for widget_idx in range(number_of_widgets):
        widget_item = page_layout.itemAt(widget_idx)
        widget = widget_item.widget()
        if isinstance(widget, QCheckBox):
            with qtbot.wait_signals([widget.toggled], timeout=2000):
                widget.toggle()
            with qtbot.wait_signals([widget.toggled], timeout=2000):
                widget.toggle()

    print("hide the editor for coverage")
    editor.toggle()
    plotter.remove_actor(actor)
    plotter.close()


def test_editor_actor_widget(qtbot, plotting) -> None:  # noqa: ARG001
    """The actor page controls must act on the actor, and pages must not pile up."""
    plotter = BackgroundPlotter(show=False, off_screen=False)
    qtbot.addWidget(plotter.app_window)
    actor = plotter.add_mesh(pyvista.Sphere())
    editor = plotter.editor
    editor.update()
    n_pages = editor.stacked_widget.count()
    assert n_pages == 2  # one renderer, one actor
    for _ in range(3):
        editor.update()
    assert editor.stacked_widget.count() == n_pages

    child_item = editor.tree_widget.topLevelItem(0).child(0)
    page = editor.stacked_widget.widget(child_item.data(0, Qt.ItemDataRole.UserRole))
    visibility = page.findChild(QCheckBox)
    opacity = page.findChild(QDoubleSpinBox)
    assert visibility.isChecked()
    assert actor.GetVisibility()
    visibility.setChecked(False)
    assert not actor.GetVisibility()
    visibility.setChecked(True)
    assert actor.GetVisibility()
    assert actor.GetProperty().GetOpacity() == 1.0
    opacity.setValue(0.5)
    assert actor.GetProperty().GetOpacity() == 0.5
    plotter.close()


def test_add_editor_without_menu_bar(qtbot, plotting) -> None:  # noqa: ARG001
    """``add_editor`` must work without a menu bar (no menu action added)."""
    plotter = BackgroundPlotter(show=False, off_screen=False, menu_bar=False)
    qtbot.addWidget(plotter.app_window)
    assert plotter.main_menu is None
    assert plotter.editor is None
    plotter.add_editor()
    assert_hasattr(plotter, "editor", Editor)
    assert plotter._editor_action is None  # noqa: SLF001
    editor = plotter.editor
    with wait_exposed(qtbot, editor):
        editor.toggle()
    assert editor.isVisible()
    plotter.close()
    assert not editor.isVisible()


@pytest.fixture
def ensure_closed():  # noqa: ANN201
    """Ensure all plotters are closed."""
    try:
        from pyvista.plotting import close_all  # noqa: PLC0415
        from pyvista.plotting.plotter import _ALL_PLOTTERS  # noqa: PLC0415
    except ImportError:  # PV < 0.40
        from pyvista.plotting.plotting import _ALL_PLOTTERS  # noqa: PLC0415
        from pyvista.plotting.plotting import close_all  # noqa: PLC0415
    close_all()  # this is necessary to test _ALL_PLOTTERS
    assert len(_ALL_PLOTTERS) == 0
    yield
    assert len(_ALL_PLOTTERS) == 0


def test_qt_interactor(qtbot, plotting, ensure_closed) -> None:  # noqa: ARG001, D103
    window = TstWindow(show=False, off_screen=False)
    qtbot.addWidget(window)  # register the main widget

    # check that TstWindow.__init__() is called
    assert_hasattr(window, "vtk_widget", QtInteractor)

    vtk_widget = window.vtk_widget  # QtInteractor

    # check that QtInteractor.__init__() is called
    assert hasattr(vtk_widget, "iren")
    assert_hasattr(vtk_widget, "render_timer", QTimer)
    # check that BasePlotter.__init__() is called
    assert_hasattr(vtk_widget, "_closed", bool)
    assert_hasattr(vtk_widget, "renderer", vtkRenderer)
    # check that QVTKRenderWindowInteractorAdapter.__init__() is called
    assert_hasattr(vtk_widget, "interactor", QVTKRenderWindowInteractor)

    interactor = vtk_widget.interactor  # QVTKRenderWindowInteractor
    render_timer = vtk_widget.render_timer  # QTimer
    renderer = vtk_widget.renderer  # vtkRenderer

    # QtInteractor does not re-render on a timer by default (see #574)
    assert not render_timer.isActive()

    window.add_sphere()
    assert np.any(window.vtk_widget.mesh.points)

    with wait_exposed(qtbot, window):
        window.show()
    with wait_exposed(qtbot, interactor):
        interactor.show()

    assert window.isVisible()
    assert interactor.isVisible()
    assert not render_timer.isActive()
    assert not vtk_widget._closed  # noqa: SLF001

    # test enable/disable interactivity
    vtk_widget.disable()
    assert not renderer.GetInteractive()
    vtk_widget.enable()
    assert renderer.GetInteractive()

    window.close()

    assert not window.isVisible()
    assert not interactor.isVisible()
    assert not render_timer.isActive()

    # check that BasePlotter.close() is called
    assert vtk_widget._closed  # noqa: SLF001


@pytest.mark.parametrize(
    ("auto_update", "interval"),
    [(None, None), (False, None), (0, None), (True, 1000), (5.0, 200)],
)
def test_qt_interactor_auto_update(qtbot, plotting, ensure_closed, auto_update, interval) -> None:  # noqa: ARG001
    """QtInteractor's render timer is off by default and opt-in (see #574)."""
    kwargs = {} if auto_update is None else {"auto_update": auto_update}
    plotter = QtInteractor(off_screen=True, **kwargs)
    qtbot.addWidget(plotter)
    assert plotter.render_timer.isActive() is (interval is not None)
    if interval is not None:
        assert plotter.render_timer.interval() == interval
        qtbot.wait_signals([plotter.render_timer.timeout], timeout=interval + 500).wait()
    plotter.close()
    assert not plotter.render_timer.isActive()


@pytest.mark.parametrize(("auto_update", "interval"), [(None, 200), (False, None)])
def test_background_plotter_auto_update(qtbot, plotting, ensure_closed, auto_update, interval) -> None:  # noqa: ARG001
    """BackgroundPlotter keeps its 5 Hz render timer by default."""
    kwargs = {} if auto_update is None else {"auto_update": auto_update}
    plotter = BackgroundPlotter(show=False, off_screen=True, update_app_icon=False, **kwargs)
    qtbot.addWidget(plotter.app_window)
    assert plotter.render_timer.isActive() is (interval is not None)
    if interval is not None:
        assert plotter.render_timer.interval() == interval
    plotter.close()


def test_auto_render_skips_hidden_window(qtbot, plotting, ensure_closed) -> None:  # noqa: ARG001
    """
    Auto-update timer must not render a hidden on-screen window (see #762).

    When two ``QtInteractor`` windows share an OpenGL context, letting a closed
    (hidden) window's render timer keep firing renders into an unmapped or
    finalized GL context, which freezes or crashes the *other* window. The
    timer callback must therefore skip rendering while the on-screen widget is
    not visible.
    """
    plotter = BackgroundPlotter(show=False, off_screen=False, update_app_icon=False)
    qtbot.addWidget(plotter.app_window)
    plotter.render_timer.stop()  # drive _auto_render manually and deterministically
    plotter.add_mesh(pyvista.Sphere())

    calls = []
    plotter.render = lambda *args, **kwargs: calls.append(True)  # noqa: ARG005

    # Not shown yet -> not visible -> the timer callback must skip rendering.
    assert not plotter.isVisible()
    plotter._auto_render()  # noqa: SLF001
    assert calls == []

    # Once visible, the timer callback renders normally.
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    assert plotter.isVisible()
    plotter._auto_render()  # noqa: SLF001
    assert calls == [True]

    plotter.close()


def test_auto_render_offscreen_and_after_close(qtbot, plotting, ensure_closed) -> None:  # noqa: ARG001
    """Off-screen still auto-renders; render() is a no-op after close (#762)."""
    plotter = BackgroundPlotter(show=False, off_screen=True, update_app_icon=False)
    qtbot.addWidget(plotter.app_window)
    plotter.render_timer.stop()  # drive _auto_render manually and deterministically
    plotter.add_mesh(pyvista.Sphere())

    calls = []
    plotter.render = lambda *args, **kwargs: calls.append(True)  # noqa: ARG005
    # Off-screen interactors are never "visible" but must still render.
    assert not plotter.isVisible()
    plotter._auto_render()  # noqa: SLF001
    assert calls == [True]

    # After close, the real render() must be a guarded no-op: the render window
    # has been finalized and touching its GL context can crash.
    del plotter.render  # restore the real, guarded render()
    plotter.close()
    assert plotter._closed  # noqa: SLF001
    plotter.render()  # must not raise


@pytest.mark.parametrize(
    "show_plotter",
    [
        True,
        False,
    ],
)
def test_background_plotting_axes_scale(qtbot, show_plotter, plotting) -> None:  # noqa: ARG001, D103
    plotter = BackgroundPlotter(show=show_plotter, off_screen=False, title="Testing Window")
    assert_hasattr(plotter, "app_window", MainWindow)
    window = plotter.app_window  # MainWindow
    qtbot.addWidget(window)  # register the window

    # show the window
    if not show_plotter:
        assert not window.isVisible()
        with wait_exposed(qtbot, window):
            window.show()
    assert window.isVisible()

    plotter.add_mesh(pyvista.Sphere())
    assert_hasattr(plotter, "renderer", Renderer)
    renderer = plotter.renderer
    assert len(renderer._actors) == 1  # noqa: SLF001
    assert np.any(plotter.mesh.points)

    dlg = plotter.scale_axes_dialog(show=False)  # ScaleAxesDialog
    qtbot.addWidget(dlg)  # register the dialog

    # show the dialog
    assert not dlg.isVisible()
    with wait_exposed(qtbot, dlg):
        dlg.show()
    assert dlg.isVisible()

    value = 2.0
    dlg.x_slider_group.value = value
    assert plotter.scale[0] == value
    dlg.x_slider_group.spinbox.setValue(-1)
    assert dlg.x_slider_group.value == 0
    dlg.x_slider_group.spinbox.setValue(1000.0)
    assert dlg.x_slider_group.value < 100

    plotter._last_update_time = 0.0  # noqa: SLF001
    plotter.update()
    plotter.update_app_icon()
    plotter.close()
    assert not window.isVisible()
    assert not dlg.isVisible()


def test_scale_axes_dialog_no_layout_warning(qtbot, plotting) -> None:  # noqa: ARG001
    """Building the dialog must not make Qt warn about re-parented layouts."""
    plotter = BackgroundPlotter(show=False, off_screen=False)
    qtbot.addWidget(plotter.app_window)
    messages = []

    def _handler(mode, context, message) -> None:  # noqa: ARG001
        messages.append(message)

    previous = QtCore.qInstallMessageHandler(_handler)
    try:
        dlg = plotter.scale_axes_dialog(show=False)
    finally:
        QtCore.qInstallMessageHandler(previous)
    assert not [msg for msg in messages if "QLayout" in msg]
    assert dlg.x_slider_group.parent() is not None  # adopted by the form layout
    plotter.close()


def test_background_plotting_camera(qtbot, plotting) -> None:  # noqa: ARG001, D103
    plotter = BackgroundPlotter(off_screen=False, title="Testing Window")
    plotter.add_mesh(pyvista.Sphere())

    cpos = [(0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    plotter.camera_position = cpos
    plotter.save_camera_position()
    plotter.camera_position = [(0.0, 0.0, 3.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]

    # load existing position
    # NOTE: 2 because first two (0 and 1) buttons save and clear positions
    plotter.saved_cameras_tool_bar.actions()[2].trigger()
    assert plotter.camera_position == cpos

    # the number key shortcut loads the saved position too
    key_callbacks = plotter.iren._key_press_event_callbacks  # noqa: SLF001
    assert len(key_callbacks["1"]) == 1
    plotter.camera_position = [(0.0, 0.0, 3.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    key_callbacks["1"][0]()
    assert plotter.camera_position == cpos

    # a callback of the user's own on the same key survives clearing
    calls = []
    plotter.add_key_event("1", lambda: calls.append(1))
    assert len(key_callbacks["1"]) == 2

    plotter.clear_camera_positions()
    # 2 because the first two buttons are save and clear
    assert len(plotter.saved_cameras_tool_bar.actions()) == 2
    assert plotter.saved_camera_positions == []
    # and the number key no longer jumps to the cleared position
    cpos_2 = [(0.0, 0.0, 3.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    plotter.camera_position = cpos_2
    assert len(key_callbacks["1"]) == 2
    for callback in key_callbacks["1"]:
        callback()
    assert plotter.camera_position == cpos_2
    assert calls == [1]

    # saving again reuses the key binding rather than stacking another one
    plotter.save_camera_position()
    assert len(key_callbacks["1"]) == 2
    plotter.camera_position = cpos
    key_callbacks["1"][0]()
    assert plotter.camera_position == cpos_2
    plotter.close()


def test_background_plotting_camera_off_screen_or_no_toolbar(qtbot, plotting) -> None:  # noqa: ARG001
    """Saving and clearing cameras works off screen (no iren) and without a toolbar."""
    plotter = BackgroundPlotter(off_screen=True, update_app_icon=False)
    assert plotter.iren is None
    plotter.save_camera_position()
    assert len(plotter.saved_camera_positions) == 1
    assert len(plotter.saved_cameras_tool_bar.actions()) == 3
    plotter.clear_camera_positions()
    assert plotter.saved_camera_positions == []
    assert len(plotter.saved_cameras_tool_bar.actions()) == 2
    plotter.close()

    plotter = BackgroundPlotter(off_screen=False, toolbar=False, update_app_icon=False)
    plotter.save_camera_position()  # a no-op without the camera toolbar
    assert plotter.saved_camera_positions is None
    assert "1" not in plotter.iren._key_press_event_callbacks  # noqa: SLF001
    plotter.close()


def test_background_plotting_close_gc(qtbot, plotting) -> None:  # noqa: ARG001
    """
    A closed BackgroundPlotter must be garbage-collected.

    Regression test: the toolbars/menu/editor hold closures capturing the
    plotter, kept alive by the app window's Qt objects. ``close()`` schedules
    the window for deletion so those objects (and their closures) go away,
    breaking the cycle. Without that, the plotter leaks.
    """
    plotter = BackgroundPlotter(off_screen=False, title="Testing Window")
    plotter.add_mesh(pyvista.Sphere(), scalars=pyvista.Sphere().points[:, 0])
    plotter.save_camera_position()
    ref = weakref.ref(plotter)
    realized = plotter._ctx is not None  # noqa: SLF001
    plotter.close()
    qtbot.wait(10)
    if realized:
        # Qt deleted the widget's surface with the window. A wrapper held
        # past that is handed out for whatever Qt allocates at its address
        # next (invariant 7 in rwi), e.g. QWidget.layout() returning it.
        # (plain bools: pytest's repr of a stale wrapper reads freed memory)
        surface_dropped = plotter._surface is None  # noqa: SLF001
        ctx_dropped = plotter._ctx is None  # noqa: SLF001
        assert surface_dropped, "interactor still holds the deleted Qt surface"
        assert ctx_dropped, "interactor still holds the deleted Qt context"
    del plotter
    # process the scheduled (deleteLater) deletions, then collect
    for _ in range(3):
        qtbot.wait(10)
        gc.collect()
    assert ref() is None


@pytest.mark.parametrize("other_views", [None, 0, [0], np.array([0], dtype=np.int32)])
def test_link_views_across_plotters(other_views) -> None:  # noqa: D103
    def _to_array(camera_position):  # noqa: ANN202
        return np.asarray([list(row) for row in camera_position])

    plotter_one = BackgroundPlotter(off_screen=True, title="Testing Window")
    plotter_one.add_mesh(pyvista.Sphere())

    plotter_two = BackgroundPlotter(off_screen=True, title="Testing Window")
    plotter_two.add_mesh(pyvista.Sphere())

    plotter_one.link_views_across_plotters(plotter_two, other_views=other_views)

    plotter_one.camera_position = [(0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    np.testing.assert_allclose(
        _to_array(plotter_one.camera_position),
        _to_array(plotter_two.camera_position),
    )

    plotter_two.camera_position = [(0.0, 0.0, 3.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    np.testing.assert_allclose(
        _to_array(plotter_one.camera_position),
        _to_array(plotter_two.camera_position),
    )

    plotter_one.unlink_views()
    plotter_one.camera_position = [(0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]

    with pytest.raises(AssertionError):
        np.testing.assert_allclose(
            _to_array(plotter_one.camera_position),
            _to_array(plotter_two.camera_position),
        )

    match = "Expected `other_views` type is int, or list or tuple of ints, but float64 is given"
    with pytest.raises(TypeError, match=match):
        plotter_one.link_views_across_plotters(plotter_two, other_views=[0.0])


@pytest.mark.parametrize(
    "show_plotter",
    [
        True,
        False,
    ],
)
def test_background_plotter_export_files(qtbot, tmpdir, show_plotter, plotting) -> None:  # noqa: ARG001, D103
    # setup filesystem
    output_dir = str(tmpdir.mkdir("tmpdir"))
    assert os.path.isdir(output_dir)  # noqa: PTH112

    plotter = BackgroundPlotter(show=show_plotter, off_screen=False, title="Testing Window")
    assert_hasattr(plotter, "app_window", MainWindow)
    window = plotter.app_window  # MainWindow
    qtbot.addWidget(window)  # register the window

    # show the window
    if not show_plotter:
        assert not window.isVisible()
        with wait_exposed(qtbot, window):
            window.show()
    assert window.isVisible()

    plotter.add_mesh(pyvista.Sphere())
    assert_hasattr(plotter, "renderer", Renderer)
    renderer = plotter.renderer
    assert len(renderer._actors) == 1  # noqa: SLF001
    assert np.any(plotter.mesh.points)

    dlg = plotter._qt_screenshot(show=False)  # FileDialog  # noqa: SLF001
    qtbot.addWidget(dlg)  # register the dialog

    filename = str(os.path.join(output_dir, "tmp.png"))  # noqa: PTH118
    dlg.selectFile(filename)

    # show the dialog
    assert not dlg.isVisible()
    with wait_exposed(qtbot, dlg):
        dlg.show()
    assert dlg.isVisible()

    # synchronise signal and callback
    if not BAD_INTERACTION:
        with qtbot.wait_signals([dlg.dlg_accepted], timeout=1000):
            dlg.accept()
        assert not dlg.isVisible()  # dialog is closed after accept()
        assert os.path.isfile(filename)  # noqa: PTH113

    plotter.close()
    assert not window.isVisible()


@pytest.fixture(scope="session")
def _trame_server(tmp_path_factory) -> None:
    """
    Launch the process-lifetime trame server outside any GC snapshot.

    The first vtksz export launches a trame server singleton whose helper
    keeps a ``vtkWebApplication`` (and its protocol objects) alive for the
    rest of the process by design; warm it up once so ``check_gc`` does not
    blame those objects on the first exporting test.
    """
    # VTKjs export is only guaranteed on current pyvista + VTK.
    # Older pyvista (< 0.47) still imports the deprecated `nest_asyncio`
    # package and older VTK may lack APIs that trame-vtk relies on.
    pytest.importorskip("pyvista", minversion="0.47")
    pytest.importorskip("vtk", minversion="9.6")
    with contextlib.suppress(ImportError):
        import trame_pyvista  # noqa: F401, PLC0415
    plotter = pyvista.Plotter(off_screen=True)
    plotter.add_mesh(pyvista.Cone())
    if _HAS_TRAME_COMPONENT:
        plotter.trame.export_vtksz(filename=None)
    else:
        plotter.export_vtksz(str(tmp_path_factory.mktemp("trame") / "warmup.vtksz"))
    plotter.close()


@pytest.fixture
def trame_array_cache(_trame_server, check_gc) -> None:  # noqa: ARG001
    """
    Clear trame's serializer cache before ``check_gc``'s teardown check.

    The (session-lifetime) ``SynchronizationContext`` caches every exported
    data array and only releases them via a 20-second time window, so the
    exporting test's arrays would otherwise survive it.
    """
    yield
    from trame_vtk.modules.vtk import HELPERS_PER_SERVER  # noqa: PLC0415

    for helper in HELPERS_PER_SERVER.values():
        protocol = helper._root_protocol  # noqa: SLF001
        if protocol is None:
            continue
        for link_protocol in protocol.getLinkProtocols():
            context = getattr(link_protocol, "context", None)
            if context is not None:
                context.data_array_cache.clear()


def test_background_plotter_export_vtkjs(qtbot, tmpdir, plotting, trame_array_cache) -> None:  # noqa: ARG001, D103
    # setup filesystem
    output_dir = str(tmpdir.mkdir("tmpdir"))
    assert os.path.isdir(output_dir)  # noqa: PTH112

    plotter = BackgroundPlotter(show=False, off_screen=False, title="Testing Window")
    assert_hasattr(plotter, "app_window", MainWindow)
    window = plotter.app_window  # MainWindow
    qtbot.addWidget(window)  # register the window

    # show the window
    assert not window.isVisible()
    with wait_exposed(qtbot, window):
        window.show()
    assert window.isVisible()

    plotter.add_mesh(pyvista.Sphere())
    assert_hasattr(plotter, "renderer", Renderer)
    renderer = plotter.renderer
    assert len(renderer._actors) == 1  # noqa: SLF001
    assert np.any(plotter.mesh.points)

    dlg = plotter._qt_export_vtkjs(show=False)  # FileDialog  # noqa: SLF001
    qtbot.addWidget(dlg)  # register the dialog

    filename = str(os.path.join(output_dir, "tmp.vtksz"))  # noqa: PTH118
    dlg.selectFile(filename)

    # show the dialog
    assert not dlg.isVisible()
    with wait_exposed(qtbot, dlg):
        dlg.show()
    assert dlg.isVisible()

    # synchronise signal and callback
    if not BAD_INTERACTION:
        with qtbot.wait_signals([dlg.dlg_accepted], timeout=1000):
            dlg.accept()
        assert not dlg.isVisible()  # dialog is closed after accept()

    plotter.close()
    assert not window.isVisible()

    assert os.path.isfile(filename)  # noqa: PTH113


def test_background_plotting_orbit(qtbot, plotting) -> None:  # noqa: ARG001, D103
    plotter = BackgroundPlotter(off_screen=False, title="Testing Window")
    plotter.add_mesh(pyvista.Sphere())
    # perform the orbit:
    threads_before = set(threading.enumerate())
    plotter.orbit_on_path(threaded=True, step=0.0)
    plotter.close()
    # Released pyvista's threaded orbit is fire-and-forget and close() does
    # not stop it (pyvista#8804 does). A still-running thread's frame holds the plotter, tripping
    # check_gc on runners slow enough for the orbit to outlive the test
    # (macOS Intel), so wait (best effort) for the threads the orbit spawned.
    for thread in set(threading.enumerate()) - threads_before:
        # Only pyvista's orbit worker thread (a plain Thread) can hold
        # the plotter; a stray stdlib threading.Timer from test infrastructure
        # never does and may outlive the wait, so skip it.
        if isinstance(thread, threading.Timer):
            continue
        # A thread can be enumerated before it is joinable (threading._limbo:
        # start() still in progress on another thread), where join() raises
        # "cannot join thread before it is started" -- seen on Windows. That
        # window is short, so retry rather than give the join up entirely.
        for _ in range(100):
            try:
                thread.join(timeout=10)
            except RuntimeError:  # noqa: PERF203
                time.sleep(0.01)
            else:
                break


def test_background_plotting_toolbar(qtbot, plotting) -> None:  # noqa: ARG001, D103
    with pytest.raises(TypeError, match="toolbar"):  # noqa: PT012
        p = BackgroundPlotter(off_screen=False, toolbar="foo")
        p.close()

    plotter = BackgroundPlotter(off_screen=False, toolbar=False)
    assert plotter.default_camera_tool_bar is None
    assert plotter.saved_camera_positions is None
    assert plotter.saved_cameras_tool_bar is None
    plotter.close()

    plotter = BackgroundPlotter(off_screen=False)

    assert_hasattr(plotter, "app_window", MainWindow)
    assert_hasattr(plotter, "default_camera_tool_bar", QToolBar)
    assert_hasattr(plotter, "saved_camera_positions", list)
    assert_hasattr(plotter, "saved_cameras_tool_bar", QToolBar)

    window = plotter.app_window
    default_camera_tool_bar = plotter.default_camera_tool_bar
    saved_cameras_tool_bar = plotter.saved_cameras_tool_bar

    with wait_exposed(qtbot, window):
        window.show()

    assert default_camera_tool_bar.isVisible()
    assert saved_cameras_tool_bar.isVisible()

    # triggering a view action
    plotter._view_action.trigger()  # noqa: SLF001

    plotter.close()


@pytest.mark.skipif(platform.system() == "Windows", reason="Segfaults on Windows")
def test_background_plotting_menu_bar(qtbot, plotting) -> None:  # noqa: ARG001, D103
    print("Bad call")
    with pytest.raises(TypeError, match="menu_bar"):
        BackgroundPlotter(off_screen=False, menu_bar="foo")

    print("Defaults")
    plotter = BackgroundPlotter(off_screen=False, menu_bar=False, update_app_icon=False)
    assert plotter.main_menu is None
    assert plotter._menu_close_action is None  # noqa: SLF001
    plotter.close()

    # menu_bar=True  # noqa: ERA001
    plotter = BackgroundPlotter(off_screen=False, update_app_icon=False)

    assert_hasattr(plotter, "app_window", MainWindow)
    assert_hasattr(plotter, "main_menu", QMenuBar)
    assert_hasattr(plotter, "_menu_close_action", QAction)
    assert_hasattr(plotter, "_edl_action", QAction)
    assert_hasattr(plotter, "_parallel_projection_action", QAction)

    window = plotter.app_window
    main_menu = plotter.main_menu
    assert not main_menu.isNativeMenuBar()

    with wait_exposed(qtbot, window):
        window.show()

    print("EDL action")
    render_passes = plotter.renderer._render_passes  # noqa: SLF001
    assert render_passes._edl_pass is None  # noqa: SLF001
    plotter._edl_action.trigger()  # noqa: SLF001
    assert render_passes._edl_pass is not None  # noqa: SLF001
    plotter._edl_action.trigger()  # noqa: SLF001
    assert render_passes._edl_pass is None  # noqa: SLF001

    print("Parallel projection action")
    assert not plotter.camera.GetParallelProjection()
    plotter._parallel_projection_action.trigger()  # noqa: SLF001
    assert plotter.camera.GetParallelProjection()
    # and now test reset
    plotter._parallel_projection_action.trigger()  # noqa: SLF001

    assert main_menu.isVisible()
    plotter.close()
    assert not main_menu.isVisible()
    assert plotter._last_update_time == -np.inf  # noqa: SLF001


def test_drop_event(tmpdir, qtbot) -> None:  # noqa: D103
    output_dir = str(tmpdir.mkdir("tmpdir"))
    filename = str(os.path.join(output_dir, "tmp.vtk"))  # noqa: PTH118
    mesh = pyvista.Cone()
    mesh.save(filename)
    assert os.path.isfile(filename)  # noqa: PTH113
    plotter = BackgroundPlotter(update_app_icon=False)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    point = QPointF(0, 0)
    for url, loaded in (
        (QUrl.fromLocalFile(filename + ".missing"), False),
        (QUrl.fromLocalFile(filename), True),  # a file:// URL, as a real drop delivers
    ):
        n_actors = len(plotter.renderer.actors)
        data = QMimeData()
        data.setUrls([url])
        event = QDropEvent(
            point,
            Qt.DropAction.IgnoreAction,
            data,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        event.ignore()
        plotter.dropEvent(event)
        assert event.isAccepted() is loaded
        assert len(plotter.renderer.actors) == n_actors + loaded
    plotter.close()


def test_drag_event(tmpdir) -> None:  # noqa: D103
    output_dir = str(tmpdir.mkdir("tmpdir"))
    filename = str(os.path.join(output_dir, "tmp.vtk"))  # noqa: PTH118
    mesh = pyvista.Cone()
    mesh.save(filename)
    assert os.path.isfile(filename)  # noqa: PTH113
    plotter = BackgroundPlotter(update_app_icon=False)
    for url, accepted in (
        (QUrl.fromLocalFile(filename + ".missing"), False),
        (QUrl.fromLocalFile(filename), True),  # a file:// URL, as a real drag delivers
    ):
        data = QMimeData()
        data.setUrls([url])
        args = (Qt.DropAction.IgnoreAction, data, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        try:  # Qt >= 6.12 deprecates the QPoint overload
            event = QDragEnterEvent(QPointF(0, 0), *args)
        except TypeError:
            event = QDragEnterEvent(QPoint(0, 0), *args)
        event.ignore()
        plotter.dragEnterEvent(event)
        assert event.isAccepted() is accepted
    plotter.close()


def test_gesture_event(qtbot) -> None:  # noqa: D103
    plotter = BackgroundPlotter(update_app_icon=False)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()
    gestures = [QPinchGesture()]
    event = QGestureEvent(gestures)
    plotter.gesture_event(event)
    plotter.close()


def test_background_plotting_add_callback(qtbot, monkeypatch, plotting) -> None:  # noqa: ARG001, D103
    class CallBack:
        def __init__(self, sphere) -> None:
            self.sphere = weakref.ref(sphere)

        def __call__(self):  # noqa: ANN204
            self.sphere().points[:] = self.sphere().points * 0.5

    update_count = [0]
    orig_update_app_icon = BackgroundPlotter.update_app_icon

    def update_app_icon(slf):  # noqa: ANN202
        update_count[0] = update_count[0] + 1
        return orig_update_app_icon(slf)

    monkeypatch.setattr(BackgroundPlotter, "update_app_icon", update_app_icon)
    print("Init")
    plotter = BackgroundPlotter(
        show=False,
        off_screen=False,
        title="Testing Window",
        update_app_icon=True,  # also does add_callback
    )
    assert_hasattr(plotter, "app_window", MainWindow)
    assert_hasattr(plotter, "_callback_timer", QTimer)
    assert_hasattr(plotter, "counters", list)
    assert plotter._last_update_time == -np.inf  # noqa: SLF001

    print("Sphere")
    sphere = pyvista.Sphere()
    plotter.add_mesh(sphere)
    mycallback = CallBack(sphere)
    window = plotter.app_window  # MainWindow
    callback_timer = plotter._callback_timer  # QTimer  # noqa: SLF001
    assert callback_timer.isActive()

    print("ensure that the window is shown")
    assert not window.isVisible()
    with wait_exposed(qtbot, window):
        window.show()
    assert window.isVisible()
    # Showing the window can take several seconds on slow CI VMs (macOS
    # runners especially), during which the 1 s callback timer keeps calling
    # update_app_icon -- the absolute call count up to here is
    # timing-dependent. Stop the timer and assert on deltas instead.
    callback_timer.stop()
    base_count = update_count[0]
    # don't check _last_update_time for non-inf-ness, won't be updated on Win
    plotter.update_app_icon()  # the timer doesn't call it right away, so do it
    assert update_count[0] == base_count + 1
    plotter.update_app_icon()  # internally a rate-limited no-op, but still called
    assert update_count[0] == base_count + 2
    with pytest.raises(ValueError, match="ndarray with shape"):
        plotter.set_icon(0.0)
    # Maybe someday manually setting "set_icon" should disable update_app_icon?
    # Strings also supported directly by QIcon
    plotter.set_icon(os.path.join(os.path.dirname(pyvistaqt.__file__), "data", "pyvista_logo_square.png"))  # noqa: PTH118, PTH120
    callback_timer.stop()
    assert not callback_timer.isActive()

    print("check that timers are set properly in add_callback()")
    plotter.add_callback(mycallback, interval=200, count=3)
    callback_timer = plotter._callback_timer  # QTimer  # noqa: SLF001
    assert callback_timer.isActive()
    counter = plotter.counters[-1]  # Counter

    if not BAD_INTERACTION:
        # Generous timeouts: 3 ticks of the 200 ms timer nominally take 600 ms
        # but slow CI VMs (macOS runners especially) can stall the event loop
        # for seconds at a time.
        print("ensure that self.callback_timer send a signal")
        with qtbot.wait_signals([callback_timer.timeout], timeout=10000):
            pass
        print("ensure that self.counters send a signal")
        if counter.count > 0:  # signal_finished may have fired during the wait above
            with qtbot.wait_signals([counter.signal_finished], timeout=10000):
                pass
        assert not callback_timer.isActive()  # counter stops the callback

    returned_timer = plotter.add_callback(mycallback, interval=200)
    callback_timer = plotter._callback_timer  # QTimer  # noqa: SLF001
    assert returned_timer is callback_timer
    assert callback_timer.isActive()

    # Each call returns its own timer, so an earlier one can still be stopped
    # after a later add_callback replaced ``_callback_timer``.
    calls = [0]

    def count_calls() -> None:
        calls[0] += 1

    first_timer = plotter.add_callback(count_calls, interval=10)
    later_timer = plotter.add_callback(lambda: None, interval=200)
    assert plotter._callback_timer is later_timer  # noqa: SLF001
    assert first_timer is not later_timer
    assert first_timer.isActive()
    qtbot.waitUntil(lambda: calls[0] > 0, timeout=10000)
    first_timer.stop()
    assert not first_timer.isActive()
    assert later_timer.isActive()
    n_calls = calls[0]
    qtbot.wait(100)
    assert calls[0] == n_calls  # stopped: no more callbacks

    if not BAD_INTERACTION:
        print("ensure that self.callback_timer send a signal")
        with qtbot.wait_signals([callback_timer.timeout], timeout=10000):
            pass

    plotter.close()
    assert not callback_timer.isActive()  # window stops the callback


@pytest.mark.slow
@pytest.mark.parametrize(
    "close_event",
    [
        "plotter_close",
        "window_close",
        pytest.param("q_key_press"),
        "menu_exit",
        "del_finalizer",
    ],
)
@pytest.mark.parametrize(
    "empty_scene",
    [
        True,
        False,
    ],
)
def test_background_plotting_close(qtbot, close_event, empty_scene, plotting, ensure_closed) -> None:  # noqa: ARG001, D103
    plotter = _create_testing_scene(empty_scene)

    # check that BackgroundPlotter.__init__() is called
    assert_hasattr(plotter, "app_window", MainWindow)
    assert_hasattr(plotter, "main_menu", QMenuBar)
    # check that QtInteractor.__init__() is called
    assert hasattr(plotter, "iren")
    assert_hasattr(plotter, "render_timer", QTimer)
    # check that BasePlotter.__init__() is called
    assert_hasattr(plotter, "_closed", bool)
    # check that QVTKRenderWindowInteractorAdapter._init__() is called
    assert_hasattr(plotter, "interactor", QVTKRenderWindowInteractor)

    window = plotter.app_window  # MainWindow
    main_menu = plotter.main_menu
    assert not main_menu.isNativeMenuBar()
    interactor = plotter.interactor  # QVTKRenderWindowInteractor
    render_timer = plotter.render_timer  # QTimer

    qtbot.addWidget(window)  # register the main widget

    # ensure that self.render is called by the timer
    render_blocker = qtbot.wait_signals([render_timer.timeout], timeout=500)
    render_blocker.wait()

    # ensure that the widgets are showed
    with wait_exposed(qtbot, window):
        window.show()
    with wait_exposed(qtbot, interactor):
        interactor.show()

    # check that the widgets are showed properly
    assert window.isVisible()
    assert interactor.isVisible()
    assert main_menu.isVisible()
    assert render_timer.isActive()
    assert not plotter._closed  # noqa: SLF001

    with qtbot.wait_signals([window.signal_close], timeout=500):
        if close_event == "plotter_close":
            plotter.close()
        elif close_event == "window_close":
            window.close()
        elif close_event == "q_key_press":
            qtbot.keyClick(interactor, "q")
        elif close_event == "menu_exit":
            plotter._menu_close_action.trigger()  # noqa: SLF001
        elif close_event == "del_finalizer":
            plotter.__del__()

    # check that the widgets are closed
    assert not window.isVisible()
    assert not interactor.isVisible()
    assert not main_menu.isVisible()
    assert not render_timer.isActive()

    # check that BasePlotter.close() is called
    assert plotter._closed  # noqa: SLF001


def test_multiplotter(qtbot, plotting) -> None:  # noqa: ARG001, D103
    with pytest.warns(FutureWarning, match="MultiPlotter is deprecated"):
        mp = MultiPlotter(
            nrows=1,
            ncols=2,
            window_size=(300, 300),
            show=False,
            title="Test",
            off_screen=False,
        )
    qtbot.addWidget(mp._window)  # noqa: SLF001
    mp[0, 0].add_mesh(pyvista.Cone())
    mp[0, 1].add_mesh(pyvista.Box())
    assert not mp._window.isVisible()  # noqa: SLF001
    with wait_exposed(qtbot, mp._window):  # noqa: SLF001
        mp.show()
    assert mp._window.isVisible()  # noqa: SLF001
    for p in mp._plotters:  # noqa: SLF001
        assert not p._closed  # noqa: SLF001
    with qtbot.wait_signals([mp._window.signal_close], timeout=1000):  # noqa: SLF001
        mp.close()
    for p in mp._plotters:  # noqa: SLF001
        assert p._closed  # noqa: SLF001

    # cover default show=True
    with pytest.warns(FutureWarning, match="MultiPlotter is deprecated"):
        mp = MultiPlotter(off_screen=False, menu_bar=False, toolbar=False)
    qtbot.addWidget(mp._window)  # noqa: SLF001
    with wait_exposed(qtbot, mp._window):  # noqa: SLF001
        assert mp._window.isVisible()  # noqa: SLF001
    mp.close()


def _create_testing_scene(empty_scene, show=False, off_screen=False):  # noqa: ANN202, FBT002
    if empty_scene:
        plotter = BackgroundPlotter(
            show=show,
            off_screen=off_screen,
            update_app_icon=False,
        )
    else:
        plotter = BackgroundPlotter(
            shape=(2, 2),
            border=True,
            border_width=10,
            border_color="grey",
            show=show,
            off_screen=off_screen,
            update_app_icon=False,
        )
        plotter.set_background("black", top="blue")
        plotter.subplot(0, 0)
        cone = pyvista.Cone(resolution=4)
        actor = plotter.add_mesh(cone)
        plotter.remove_actor(actor)
        plotter.add_text("Actor is removed")
        plotter.subplot(0, 1)
        plotter.add_mesh(pyvista.Box(), color="green", opacity=0.8)
        plotter.subplot(1, 0)
        cylinder = pyvista.Cylinder(resolution=6)
        plotter.add_mesh(cylinder, smooth_shading=True)
        plotter.show_bounds()
        plotter.subplot(1, 1)
        sphere = pyvista.Sphere(phi_resolution=6, theta_resolution=6)
        plotter.add_mesh(sphere)
        plotter.enable_cell_picking()
    return plotter


def assert_hasattr(variable, attribute_name, variable_type) -> None:  # noqa: D103
    __tracebackhide__ = True
    assert hasattr(variable, attribute_name)
    assert isinstance(getattr(variable, attribute_name), variable_type)


@pytest.mark.parametrize("n_win", [1, 2])
def test_sphinx_gallery_scraping(qtbot, monkeypatch, plotting, tmpdir, n_win) -> None:  # noqa: ARG001, D103
    pytest.importorskip("sphinx_gallery")
    if BAD_INTERACTION:
        pytest.skip("Test freezes with BAD_INTERACTION")
    if n_win == 2 and API_NAME == "PySide6" and sys.platform == "linux":
        pytest.skip("Problems with PySide6 with multiple windows")
    if n_win == 2 and sys.platform == "win32":
        pytest.skip("Problems on Windows with multiple windows")
    monkeypatch.setattr(pyvista, "BUILDING_GALLERY", True)

    print(f"Initialize {n_win} plotter(s)")
    plotters = [BackgroundPlotter(off_screen=False, editor=False, show=True) for _ in range(n_win)]

    # Adapted from pyvista/tests/test_scraper.py
    print("Initialize scraper")
    scraper = Scraper()
    src_dir = str(tmpdir)
    out_dir = op.join(str(tmpdir), "_build", "html")  # noqa: PTH118
    img_fnames = [op.join(src_dir, "auto_examples", "images", f"sg_img_{n}.png") for n in range(n_win)]  # noqa: PTH118
    gallery_conf = {"src_dir": src_dir, "builder_name": "html"}
    target_file = op.join(src_dir, "auto_examples", "sg.py")  # noqa: PTH118
    block = None
    block_vars = {
        "image_path_iterator": (img for img in img_fnames),
        "example_globals": {"a": 1},
        "target_file": target_file,
    }
    os.makedirs(op.dirname(img_fnames[0]))  # noqa: PTH103, PTH120
    for img_fname in img_fnames:
        assert not os.path.isfile(img_fname)  # noqa: PTH113
    os.makedirs(out_dir)  # noqa: PTH103
    print("Scraping")
    scraper(block, block_vars, gallery_conf)
    for img_fname in img_fnames:
        assert os.path.isfile(img_fname)  # noqa: PTH113
    print("Closing")
    for plotter in plotters:
        plotter.close()


_skip_darwin_intel = pytest.mark.skipif(
    sys.platform == "darwin" and platform.machine() == "x86_64",
    reason="Takes ~3 minutes per param on macOS Intel CI runners",
)


@pytest.mark.slow
@pytest.mark.parametrize(
    "aa",
    [
        pytest.param(False, marks=_skip_darwin_intel),
        "fxaa",
        pytest.param("msaa", marks=_skip_darwin_intel),
        # TODO: SSAA renders correctly now (xpasses), but a ref cycle in  # noqa: FIX002, TD002, TD003
        # PyVista keeps VTK objects alive and fails the GC check on some CI
        # configurations (the xfail also covers that teardown error).
        pytest.param(
            "ssaa",
            marks=pytest.mark.xfail(reason="ref cycle in PyVista prevents GC", strict=False),
        ),
    ],
)
def test_background_plotting_plots(qtbot, plotting, ensure_closed, aa) -> None:  # noqa: ARG001, C901, D103, PLR0912
    print("Init")
    plotter = BackgroundPlotter(
        show=True,
        off_screen=False,
        shape=(2, 2),
        border=False,
        auto_update=False,
        menu_bar=False,
        toolbar=False,
        update_app_icon=False,
    )
    print("Check skips")
    # Realizes the GL context, which the expose below otherwise waits on
    print("Ren window capabilities")
    gpu_info_full = plotter.render_window.ReportCapabilities()
    skip_reason = None
    if aa == "fxaa":  # Breaks on Windows and mesa
        if platform.system() == "Windows":
            skip_reason = "FXAA segfaults Windows"
        else:
            # Check if Mesa
            gpu_info = re.findall("OpenGL version string:(.+)\n", gpu_info_full)
            gpu_info = " ".join(gpu_info).lower()
            is_mesa = "mesa" in gpu_info.split()
            if is_mesa:
                skip_reason = "FXAA broken on Mesa"
    if skip_reason:
        print("Skipping test")
        plotter.close()
        pytest.skip(skip_reason)
    print("Background")
    plotter.set_background("black")
    cone = pyvista.Cone(resolution=4)
    for ri in range(2):
        for ci in range(2):
            plotter.subplot(ri, ci)
            plotter.add_mesh(cone)
            plotter.camera.zoom(3)  # 5 magnifies so far that macOS software rendering drops parts of the cone
            if aa:
                print("Enabling AA")
                plotter.enable_anti_aliasing(aa_type=aa)
    print("Waiting")
    with wait_exposed(qtbot, plotter):
        plotter.window().show()
    if sys.platform == "darwin":
        # On macOS >= 26, Qt >= 6.10 disables OpenGL process-wide when the GL
        # context would use the Apple *software* renderer (qtbase a9ca1aef2291:
        # NSOpenGLContext crashes; GitHub Actions arm64 VMs hit this), so the
        # QOpenGLWidget never gets a GL context and nothing can render. Where a
        # software context is still handed out (e.g. Qt 6.11 on the same VMs,
        # or older macOS), the arm64 software renderer draws with a corrupted
        # view transform. Either way no meaningful pixel assertion is possible.
        skip_reason = None
        if plotter.interactor._ctx is None:  # noqa: SLF001
            skip_reason = "Qt did not provide a GL context (macOS software GL)"
        elif platform.machine() == "arm64" and "Apple Software Renderer" in plotter.render_window.ReportCapabilities():
            skip_reason = "Apple software GL renders a corrupted view on arm64"
        if skip_reason:
            plotter.close()
            pytest.skip(skip_reason)
    # `image` grabs the buffer as-is, and `plotter.render()` is deferred on Darwin, so draw synchronously
    plotter.render_window.Render()
    img = np.array(plotter.image)
    drawn = img.any(-1)
    del img
    print(f"Drawn {drawn.mean():.3f}")
    if not BAD_INTERACTION:
        # The cone covers 0.63 of the frame at this zoom on every platform measured
        assert 0.55 < drawn.mean() < 0.70
    plotter.close()


def test_make_current_from_worker_thread(qtbot) -> None:
    """A cross-thread MakeCurrent must not abort the process (invariant 6)."""
    from qtpy.QtGui import QOpenGLContext  # noqa: PLC0415

    plotter = BackgroundPlotter()
    qtbot.addWidget(plotter.app_window)
    with wait_exposed(qtbot, plotter.app_window):
        plotter.app_window.show()

    # Call the observer rather than render_window.MakeCurrent(): VTK's event dispatch
    # is not thread-safe, so going through it races whatever the GUI thread is
    # doing and access-violates on Windows for reasons the guard cannot fix.
    # This is the function the guard lives in, and the only part of a render
    # this widget owns. Without the guard Qt aborts the whole run here rather
    # than failing this test.
    interactor = plotter.interactor
    errors: list[BaseException] = []
    current: list[bool] = []

    def worker() -> None:
        try:
            interactor._cb_make_current(None, None)  # noqa: SLF001
            current.append(QOpenGLContext.currentContext() is not None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    # Deliberately not qtbot.waitUntil: that pumps the event loop, which lets
    # the GUI thread render while the worker is inside the observer.
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert not errors
    assert current == [False]  # skipped, rather than made current off-thread
    plotter.close()


@pytest.mark.parametrize(
    ("env", "platform_name", "expected"),
    [
        # The bug: a Wayland session with Qt forced through XWayland, so
        # pyvista would probe with an EGL render window in a GLX process.
        ({"WAYLAND_DISPLAY": "wayland-0"}, "xcb", "vtkXOpenGLRenderWindow"),
        # Native Wayland: pyvista's guess is already EGL, and saying so here
        # would also flip uses_egl() and downgrade FXAA to SSAA.
        ({"WAYLAND_DISPLAY": "wayland-0"}, "wayland", None),
        # No compositor: pyvista never reaches for EGL, nothing to correct.
        ({}, "xcb", None),
        # An explicit choice outranks ours.
        (
            {"WAYLAND_DISPLAY": "wayland-0", "VTK_DEFAULT_OPENGL_WINDOW": "vtkEGLRenderWindow"},
            "xcb",
            None,
        ),
        # Neither offscreen nor minimal implies GLX.
        ({"WAYLAND_DISPLAY": "wayland-0"}, "offscreen", None),
    ],
)
def test_gl_backend_for(monkeypatch, env, platform_name, expected) -> None:
    """Only a Wayland session that Qt did not join gets its backend corrected."""
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("VTK_DEFAULT_OPENGL_WINDOW", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert _gl_backend_for(platform_name) == expected


def test_declared_gl_backend_is_scoped(qapp, monkeypatch) -> None:
    """The declaration is borrowed for the probe, never left behind."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("VTK_DEFAULT_OPENGL_WINDOW", raising=False)
    inside = []
    with _declared_gl_backend():
        inside.append(os.environ.get("VTK_DEFAULT_OPENGL_WINDOW"))
    assert "VTK_DEFAULT_OPENGL_WINDOW" not in os.environ
    # xcb is the only platform that gets a declaration; anything else is a
    # no-op, and this suite runs under both
    platform_name = qapp.platformName()
    expected = "vtkXOpenGLRenderWindow" if platform_name.startswith("xcb") else None
    assert inside == [expected]


def test_declared_gl_backend_restores_on_error(qapp, monkeypatch) -> None:  # noqa: ARG001
    """A failing probe must not leak the declaration either."""
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("VTK_DEFAULT_OPENGL_WINDOW", raising=False)
    msg = "boom"
    with pytest.raises(RuntimeError, match=msg), _declared_gl_backend():
        raise RuntimeError(msg)
    assert "VTK_DEFAULT_OPENGL_WINDOW" not in os.environ
