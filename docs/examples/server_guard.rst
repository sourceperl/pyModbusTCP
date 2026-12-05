Server: access rules with a Guard
=================================

A Guard calls a function of the application for each access of a client: here the engineering networks (and this host, to try it) write the set points, the measurements are written by the application only, and a maintenance coil locks the set points ("slave device busy"). The rules work the same over IPv4, IPv6 and a dual stack.

.. literalinclude:: ../../examples/server_guard.py
   :caption: examples/server_guard.py
   :language: python
