.. _qt_ref:

Usage
-----

PyVista has an interface for placing plots in ``pyvistaqt`` that extends the
functionality of the ``QVTKRenderWindowInteractor`` class.
The ``pyvistaqt.QtInteractor`` class allows you to have the same functionality
of the ``Plotter`` class within a Qt application.
This simplifies adding meshes, updating, and controlling them when using
Qt.

.. warning::
   Please do keep in mind that the ``BackgroundPlotter`` **does not** create its
   own event loop by default. By design, the plotter will look for an
   active instance of ``QApplication`` instead. So in the end, it is up to the
   user to manage this event loop and there are several ways to achieve this.
   For example, it's possible to start Python interactively with ``python -i``,
   use ``ipython`` or execute the Qt event loop by adding ``plotter.app.exec()``
   to the end of the following code.


Background Plotting
~~~~~~~~~~~~~~~~~~~

Normal PyVista plotting windows exhibit blocking behavior, but it is possible
to plot in the background and update the plotter in real-time using the
``BackgroundPlotter`` object.  This requires ``pyvistaqt``, but otherwise appears
and functions like a normal PyVista ``Plotter`` instance. For example:

.. code:: python

    import pyvista as pv
    from pyvistaqt import BackgroundPlotter

    sphere = pv.Sphere()

    plotter = BackgroundPlotter()
    plotter.add_mesh(sphere)

    # can now operate on the sphere and have it updated in the background
    sphere.points *= 0.5


Multiple Plotters
~~~~~~~~~~~~~~~~~

.. deprecated:: 0.13
   ``MultiPlotter`` is deprecated and will be removed in 0.14. Use
   ``BackgroundPlotter`` with its ``shape`` argument instead, or embed
   multiple ``QtInteractor`` instances directly in your own ``QLayout``
   for full control:

   .. code:: python

       import pyvista as pv
       from pyvistaqt import BackgroundPlotter

       plotter = BackgroundPlotter(shape=(2, 2))
       plotter.subplot(0, 0)
       plotter.add_mesh(pv.Sphere())
       plotter.subplot(0, 1)
       plotter.add_mesh(pv.Cylinder())
       plotter.subplot(1, 0)
       plotter.add_mesh(pv.Cube())
       plotter.subplot(1, 1)
       plotter.add_mesh(pv.Cone())

The following example shows how to use an interface with multiple plotters. Each
plotter can be selected and functions like a normal PyVista ``Plotter`` instance:

.. code:: python

    import pyvista as pv
    from pyvistaqt import MultiPlotter

    mp = MultiPlotter(nrows=2, ncols=2)
    mp[0, 0].add_mesh(pv.Sphere())
    mp[0, 1].add_mesh(pv.Cylinder())
    mp[1, 0].add_mesh(pv.Cube())
    mp[1, 1].add_mesh(pv.Cone())


Example PyVista QtInteractor application
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The following example shows how to create a simple application that adds a
sphere to an empty plotting window.

.. code:: python

    import sys

    from qtpy import QtWidgets

    import numpy as np

    import pyvista as pv
    from pyvistaqt import QtInteractor, MainWindow

    class MyMainWindow(MainWindow):

        def __init__(self, parent=None, show=True):
            QtWidgets.QMainWindow.__init__(self, parent)

            # create the frame
            self.frame = QtWidgets.QFrame()
            vlayout = QtWidgets.QVBoxLayout()

            # add the pyvista interactor object
            self.plotter = QtInteractor(self.frame)
            vlayout.addWidget(self.plotter.interactor)
            self.signal_close.connect(self.plotter.close)

            self.frame.setLayout(vlayout)
            self.setCentralWidget(self.frame)

            # simple menu to demo functions
            mainMenu = self.menuBar()
            fileMenu = mainMenu.addMenu('File')
            exitButton = QtWidgets.QAction('Exit', self)
            exitButton.setShortcut('Ctrl+Q')
            exitButton.triggered.connect(self.close)
            fileMenu.addAction(exitButton)

            # allow adding a sphere
            meshMenu = mainMenu.addMenu('Mesh')
            self.add_sphere_action = QtWidgets.QAction('Add Sphere', self)
            self.add_sphere_action.triggered.connect(self.add_sphere)
            meshMenu.addAction(self.add_sphere_action)

            if show:
                self.show()

        def add_sphere(self):
            """ add a sphere to the pyqt frame """
            sphere = pv.Sphere()
            self.plotter.add_mesh(sphere, show_edges=True)
            self.plotter.reset_camera()


    if __name__ == '__main__':
        app = QtWidgets.QApplication(sys.argv)
        window = MyMainWindow()
        sys.exit(app.exec())


.. figure:: ./images/user-generated/qt_plotting_sphere.png
    :width: 600pt

    PyVista QtInteractor in a Qt application


Keeping the scene up to date
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

PyVista methods such as ``add_mesh``, ``remove_actor`` and camera changes
re-render the scene themselves, and so does interacting with the mouse.
Changing data in place does not: after ``mesh.points[:] = new_points``, call
``plotter.render()`` to show the change.

The ``auto_update`` argument adds a timer that re-renders the whole scene a
given number of times per second whether or not anything changed, so in-place
changes show up without calling ``render()``. It defaults to ``5.0`` for
``BackgroundPlotter``, which is meant for interactive scripting, and to
``False`` for ``QtInteractor``, where your application controls when to
render. Every timed render costs as much as any other render, and that cost
grows with window size and scene complexity. With software OpenGL (such as
Mesa llvmpipe, common in virtual machines and remote sessions) a timer can keep
several CPU cores busy while the window is idle. If you see high idle CPU use,
pass ``auto_update=False`` and call ``render()`` after your changes:

.. code:: python

    plotter = BackgroundPlotter(auto_update=False)
    mesh = pv.Sphere()
    plotter.add_mesh(mesh)
    mesh.points *= 0.5
    plotter.render()

.. versionchanged:: 0.15
   ``QtInteractor`` no longer re-renders on a timer by default
   (``auto_update`` changed from ``5.0`` to ``False``). Pass
   ``auto_update=5.0`` to restore the previous behavior.


Using Different Qt bindings
~~~~~~~~~~~~~~~~~~~~~~~~~~~

To use different Qt bindings you must first install them.
For example, to use *PySide6*, you install it via:

.. code:: bash

    pip install PySide6


Then you set the ``QT_API`` value to the specific binding you would
like to use:

.. code:: python

    os.environ["QT_API"] = "pyside6"

Please refer to the
`*QtPy* documentation page <https://github.com/spyder-ide/qtpy>`_
for more information.
