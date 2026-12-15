Use this guide when a Bambu Lab P1S moves without depositing plastic, the filament will not unload, or the cutter lever sticks. Tap a photo to see Bambu Lab’s full-size reference.

> [!CAUTION]
> Stop the job. Turn off the heaters. Let the nozzle cool below 50 °C, then switch off and unplug the printer before touching the toolhead, blade or wiring. Keep fingers away from the cutter edge.

## Load from the AMS

If the screen says **External filament is missing**, check which Load button you used before taking the printer apart. The Load command on the P1S display expects the **external spool**. It cannot select one of the four AMS trays.

1. Cancel an unintended external load on the printer. Wait for the printer to return to idle. Resolve any cutter or retraction error before retrying.
2. With the toolhead fully assembled and the cutter moving freely, open **Print Pantry → Printers → Bambu P1S**. Check the tray colors and materials. If a tray is already active, unload it first. Choose **Load A3** for the third tray or **Load A4** for the fourth and confirm. Watch for the tray name and **Filament detected**. That sensor cannot verify flow through the nozzle. Stay with the printer and check for plastic during the purge.
3. For a Print Pantry print, check the slot under **Print with** before starting. A3 is the third tray and A4 is the fourth. Check the material and color each time you change spools.

[P1S loading walkthrough](https://nozzlenotes.com/articles/filament/how-to-change-filament-bambu-p1s)

## Heat and check flow in Print Pantry

Open **Printers → Bambu P1S → Maintenance · Heat & filament**. Cancel any unfinished external load on the P1S first. Keep the toolhead assembled, clear the area under the nozzle and stay with the printer.

1. Set the nozzle temperature from the spool label. Watch the current temperature reach the target. Bed heat is separate and unnecessary for a flow check.
2. When the sensor detects filament and the nozzle is hot, choose **Extrude 5 mm** once. Watch for fresh plastic. If nothing comes out or the drive clicks, stop. Repeated attempts can grind the filament.
3. **Retract 5 mm** only backs up a short distance. To remove a loaded AMS spool from the toolhead, use **Unload** in the AMS section and wait for the cutter and rewind cycle. Never force a stuck cutter.
4. Choose **Both heaters off** after maintenance and verify the targets return to zero. Let the toolhead cool and unplug the printer before disassembly.

## Decide where to start

- **0700-8004** means the AMS failed to pull filament back. Check the spool for a crossed winding and the visible PTFE tubes for broken filament or a tight bend.
- **0700-4500-0002-0003** means the printer did not detect the cutter returning. Check the lever, blade and sensor connection. A sticking lever alone does not prove the nozzle is clogged.
- **Loaded in Print Pantry** identifies a configured material in a tray. The toolhead sensor detects filament at the sensor. Neither confirms that plastic is leaving the nozzle.

If the cutter sticks or unloading has already failed, stop retrying. The cutter sits below the drive gears. Pressing it can cut the strand while the gears still grip the upper end.

## 1. Expose the toolhead

Gather 1.5 mm and 2 mm hex keys, tweezers, a small brush and a tray for screws. Photograph the wiring before unplugging anything. Keep each group of screws separate.

1. Lift the magnetic front cover just far enough to reach its fan plug. Support the cover and disconnect the plug by its housing.
2. Follow the numbered photo to disconnect the extruder sensor and hotend leads. The thin sensor ribbon marked **1** is fragile. Release the wires from the retaining clips.

[Toolhead connectors and sensor ribbon](https://wiki.bambulab.com/p1/maintenance/extruder-maintenance/p1_extruder_removal_step_1.jpeg)

## 2. Release the cutter

Support the spring-loaded lever on the left. If it moves freely, hold it in while loosening the retaining screw with the **1.5 mm** key. Ease the lever down until the blade clears the extruder. Remove the loose blade carefully and set it aside.

[Lever retaining screw](https://wiki.bambulab.com/p1/maintenance/extruder-unit/loosen_the_screw.jpg) [Released lever](https://wiki.bambulab.com/p1/maintenance/extruder-unit/cutter_lever.jpg)

> [!WARNING]
> If the lever will not move or the blade stays trapped, stop. Do not pry the blade, force the filament or pull the hotend away from the gears.

## 3. Remove the assembly

Follow the [P1 cleaning procedure](https://wiki.bambulab.com/en/P1/maintenance/extruder-cleaning-guide) for the assembly. If the filament is still bridging the hotend and extruder, keep them together. The separate [hotend replacement procedure](https://wiki.bambulab.com/en/p1/maintenance/complete-hot-end-assembly) assumes the filament has already unloaded.

1. Support the assembly. Remove mounting screws **1, 2 and 3** with the **2 mm** key.
2. Loosen guide screws **4 and 5** slightly with the **1.5 mm** key. Press the tube collar toward the extruder and slide the PTFE tube out.
3. Lift the assembly free only if the wiring, tube and filament allow it. If it is still tethered or resists, stop and get help from Bambu support.

[Mounting screws 1–3 and guide screws 4–5](https://wiki.bambulab.com/p1/maintenance/extruder-maintenance/remove_the_extruder_screws.jpeg)

## 4. Check the gears on the bench

The numbering starts over in the next photo. Remove housing screws **1–4**. Loosen the idler screw **5** halfway to relieve spring pressure. Keep track of the small bearing as you lift out the yellow gear and idler. If a gear binds, follow the detailed cleaning guide before proceeding.

[Gear housing and tension screw](https://wiki.bambulab.com/p1/maintenance/extruder-maintenance/disassemble_the_p1_series_extruder.jpeg)

Look for flattened PETG, a swollen end or a loose fragment between the gears and cutter. Lift out loose pieces with tweezers and brush debris out of the teeth. Stop if filament remains fused inside the hotend. Do not push it deeper or apply heat with loose wiring.

## 5. Reassemble and verify

1. Refit the bearing, gears, idler and housing. Follow [Bambu’s P1 assembly photos](https://wiki.bambulab.com/en/p1/maintenance/extruder-unit#assembly) to seat the blade tabs in the lever and slide the blade into its guide.
2. Check that the lever springs back unassisted. Reconnect the sensor, hotend, fans and PTFE tube. Secure the wiring and refit the cover before powering up.
3. Run a supervised load and unload. Confirm fresh plastic actually exits into the purge chute. If the lever sticks again, the gears click or no plastic emerges, stop and cool down before further inspection.
4. Once extrusion is reliable, run a small first-layer check before a flow calibration or a long print. A flow adjustment cannot clear a mechanical blockage.
