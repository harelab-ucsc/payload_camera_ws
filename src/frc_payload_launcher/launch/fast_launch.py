#!/usr/bin/env python3
import os

from launch import LaunchDescription
from launch_ros.actions import Node
from launch.actions import ExecuteProcess, RegisterEventHandler, TimerAction, DeclareLaunchArgument, Shutdown
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch.event_handlers import OnProcessStart, OnProcessExit

from datetime import datetime


def generate_launch_description():
    # Declare arguments
    val = "/home/pi5-alpha/ros2/ros2_iron/src/inertial-sense-sdk/ros2/launch/example_params.yaml"

    force_cal_arg = DeclareLaunchArgument(
        "force_cal",
        default_value="false",
        description=(
            "Set to 'true' to skip the 6 m AGL altitude gate and run "
            "auto-calibration immediately on startup. Use only for ground "
            "testing — in normal flight this should be 'false'."
        ),
    )

    yaml_param_file_arg = DeclareLaunchArgument(
        "yaml_param_file",
        default_value=val,
        description="Path to the YAML parameter file for the inertial_sense_ros2 node",
    )

    antenna_offset_gps1_arg = DeclareLaunchArgument(
        "antenna_offset_gps1",
        default_value="[-0.02, 0.48, -0.36]",  # Default value; update as needed
        description="Offset for GPS1 antenna",
    )

    mag_declination_arg = DeclareLaunchArgument(
        "mag_declination",
        default_value="0.222",  # Default value; update as needed
        description="Magnetic declination value",
    )
    record_images_arg = DeclareLaunchArgument(
        "record_images",
        default_value="false",
        description=(
            "Set to 'true' to also record the raw camera topics (bench replay; "
            "the 5120x800 16-bit quads are large)."
        ),
    )

    click_filepath_arg = DeclareLaunchArgument(
        "click_filepath",
        default_value="",
        description="Survey clicks CSV for flight_db_node (empty: no clicks)",
    )

    # Get the argument values
    yaml_param_file = LaunchConfiguration("yaml_param_file")
    antenna_offset_gps1 = LaunchConfiguration("antenna_offset_gps1")
    mag_declination = LaunchConfiguration("mag_declination")
    force_cal = LaunchConfiguration("force_cal")
    record_images = LaunchConfiguration("record_images")
    click_filepath = LaunchConfiguration("click_filepath")

    # ------------------------------------------------------------------
    # PPS node — shared by both cameras
    # ------------------------------------------------------------------
    pps = Node(
        package="pps_time_pub",
        executable="pps_time_pub",
        name="pps_time_pub",
        output="screen",
        parameters=[{
            "pps_device": "/dev/pps0",
            "pps_topic": "/pps/time",
            "use_sudo": True,
        }],
    )

    # -------------------------------------------------------------------
    # Radar altimeter, spectrometer, and INS nodes
    # -------------------------------------------------------------------
    radalt = Node(
        package="ros2_radalt", executable="radalt", name="radalt", output="screen"
    )

    spectrometer = Node(
        package="as7265x_at",
        executable="as7265x_at_node",
        name="as7265x_at_node",
        output="screen",
    )

    # Inertial Sense node with parameters
    inertial_sense_node = Node(
        package="inertial_sense_ros2",
        executable="new_target",
        name="inertial_sense_node",
        output="screen",
        arguments=[yaml_param_file],
        parameters=[
            {"antenna_offset_gps1": antenna_offset_gps1},
            {"mag_declination": mag_declination},
        ],
    )

    # ------------------------------------------------------------------
    # cam0 — mono sensor (arducam-pivariety 4-000c)
    # ------------------------------------------------------------------
    cam0 = Node(
        package="camera_ros",
        executable="camera_node",
        name="camera_node",
        namespace="cam0",
        output="screen",
        parameters=[
            {"camera": 0},
            {"role": "raw"},
            {"width": 5120},
            {"height": 800},
            {"frame_id": "cam0_optical_frame"},
#            {"format": "R16"},
            # FrameDurationLimits is a [min, max] span in microseconds.
            # Sensor max is 199977 µs (≈5 fps); actual capture rate is set by
            # the external PWM trigger in rpi_pwm_interface.py (currently 3 Hz).
            {"FrameDurationLimits": [199977, 199977]},
            {"AeEnable": False},
            {"ExposureTimeMode": 1},
            {"AnalogueGainMode": 1},
            {"ExposureTime": 1000},
            {"AnalogueGain": 1.0},
            {"jpeg_quality": 15},

        ],
    )

    # ------------------------------------------------------------------
    # cam1 — color Bayer sensor (arducam-pivariety 6-000c)
    # ------------------------------------------------------------------
    # NOTE: FrameDurationLimits is intentionally omitted for cam1.
    # cam1 uses SBGGR16 (Bayer/ISP), where the "still" role implicitly
    # activates ExposureTimeMode=Manual. Pinning FrameDurationLimits
    # [min==max] also implicitly sets ExposureTime, triggering a libcamera
    # conflict that produces a spurious warning and unreliable AE state.
    # Actual capture rate is controlled by the external PWM trigger.
    cam1 = Node(
        package="camera_ros",
        executable="camera_node",
        name="camera_node",
        namespace="cam1",
        output="screen",
        parameters=[
            {"camera": 1},
            {"role": "raw"},
            {"width": 5120},
            {"height": 800},
            {"frame_id": "cam1_optical_frame"},
#            {"format": "SBGGR16"},
            # {"FrameDurationLimits": [199977, 199977]},
#            {"AeEnable": False},
#            {"ExposureTimeMode": 1},
#            {"AnalogueGainMode": 1},
#            {"ExposureTime": 1000},
#            {"AnalogueGain": 1.0},
            {"jpeg_quality": 15},
        ],
    )

    # ------------------------------------------------------------------
    # MicaCRPCal — panel scan node.
    # Waits for /cal/exposure_locked from auto_cal (published once cameras are
    # locked at flight exposure settings at 6 m AGL), then opens a 30 s window
    # to detect the CRP QR tag via cam0.  On confirmation it extracts per-band
    # panel DN at the locked exposure, applies the certified CRP albedo, and
    # publishes 4 reflectance correction factors on /panel_cal/irradiance
    # (latched).  Exits after publishing or timeout.
    # NOTE: place the panel flat on the ground below the hovering drone,
    # in direct sunlight with NO shadow on the reflective surface.
    # ------------------------------------------------------------------
#    panel_scan = Node(
#        package="mica_crp_cal",
#        executable="panel_scan",
#        name="panel_scan",
#        output="screen",
#        parameters=[{"force_cal": force_cal}],
#    )

    # ------------------------------------------------------------------
    # AutoCalNode — exposure lock + irradiance reference at 6 m AGL.
    # Subscribes to radalt, cam0, cam1, and the spectrometer. Waits for the
    # drone to clear 6 m, binary-searches ExposureTime and AnalogueGain for
    # each camera (preferring low gain to minimise noise), locks both cameras,
    # then publishes the spectrometer snapshot on /panel_cal/spec_ref (latched)
    # for stream_processor's per-cycle irradiance ratio correction.
    # Starts at t=6 s so both cameras are live and publishing.
    # ------------------------------------------------------------------
#    auto_cal = Node(
#        package="mica_crp_cal",
#        executable="auto_cal",
#        name="auto_cal",
#        output="screen",
#        parameters=[{"force_cal": force_cal}],
#    )

    # ------------------------------------------------------------------
    # stream_processor — PPS-synced save node (does split + spectral
    # correction + debayer in-process via the C++ extension; no
    # intermediate image topics on DDS)
    # ------------------------------------------------------------------
    now = datetime.now()
    flight_dir = now.strftime("%Y-%m-%d_%H:%M:%S")  # under ~, as sync_node resolves it
    sync_node = Node(
        package="stream_processor",
        executable="sync_node",
        name="sync_node",
        output="screen",
        parameters=[{
            "db_name": "flight_data",
            "img_format": ".jpeg",
            "dir_name": flight_dir,
            "calibration_path": "sensor_params/birdseye_v2_camchain.yaml",
            "framerate": 1.0,
            "gsd_m": 0.03,   # metres/pixel — update once optics are calibrated,
            "require_calibration": False,
        }],
    )

    # ------------------------------------------------------------------
    # flight_db_node (birdseye) — records each /sync/capture_complete into
    # flight_data.db next to the images sync_node saves
    # ------------------------------------------------------------------
    flight_db = Node(
        package="birdseye",
        executable="flight_db_node",
        name="flight_db_node",
        output="screen",
        parameters=[{
            "save_dir": os.path.join(os.path.expanduser("~"), flight_dir),
            "click_filepath": click_filepath,
        }],
    )

    topics_to_record = [
        '/as7265x/calibrated_values',
        '/ins_quat_uvw_lla',
        '/odom_ins_enu',
        '/pps/time',
        '/rad_altitude',
        '/sync/capture_complete'
    ]
    camera_topics = [
        '/cam0/camera_node/camera_info',
        '/cam0/camera_node/image_raw',
        '/cam1/camera_node/camera_info',
        '/cam1/camera_node/image_raw',
    ]
    bag_record = ExecuteProcess(
            cmd=['ros2', 'bag', 'record'] + topics_to_record,
            output='screen',
            condition=UnlessCondition(record_images),
    )
    bag_record_images = ExecuteProcess(
            cmd=['ros2', 'bag', 'record'] + topics_to_record + camera_topics,
            output='screen',
            condition=IfCondition(record_images),
    )

    # ------------------------------------------------------------------
    # Sequencing:
    #   t=0.0s   pps starts
    #   t=2.0s   cam0 starts
    #   t=4.0s   cam1 starts (staggered to avoid I2C init collision)
    #   t=6.0s   sync_node (stream_processor) and flight_db_node start
    #   t=10.0s  ros2 bag record starts
    # ------------------------------------------------------------------
    delayed_cam0 = RegisterEventHandler(
        OnProcessStart(
            target_action=pps,
            on_start=[
                TimerAction(
                    period=2.0,
                    actions=[cam0],
                )
            ],
        )
    )

    delayed_cam1 = RegisterEventHandler(
        OnProcessStart(
            target_action=pps,
            on_start=[
                TimerAction(
                    period=4.0,
                    actions=[cam1],
                )
            ],
        )
    )

    delayed_sync = RegisterEventHandler(
        OnProcessStart(
            target_action=pps,
            on_start=[
                TimerAction(
                    period=6.0,
                    actions=[sync_node, flight_db],
                )
            ],
        )
    )

    delayed_record = RegisterEventHandler(
        OnProcessStart(
            target_action=pps,
            on_start=[
                TimerAction(
                    period=10.0,
                    actions=[bag_record, bag_record_images],
                )
            ],
        )
    )

    # panel_scan and auto_cal both start at t=6 s (both cameras live).
    # panel_scan self-gates on /cal/exposure_locked published by auto_cal,
    # so the actual QR scan window only opens after cameras are locked.
 #   delayed_panel_scan = RegisterEventHandler(
 #       OnProcessStart(
 #           target_action=pps,
 #           on_start=[
 #               TimerAction(
 #                   period=6.0,
 #                   actions=[panel_scan],
 #               )
 #           ],
 #       )
 #   )

    # auto_cal starts at t=6 s and self-gates on radalt > 6 m before running
    # the exposure binary search.
 #   delayed_auto_cal = RegisterEventHandler(
 #       OnProcessStart(
 #           target_action=pps,
 #           on_start=[
 #               TimerAction(
 #                   period=6.0,
 #                   actions=[auto_cal],
 #               )
 #           ],
 #       )
 #   )

    return LaunchDescription(
        [
            force_cal_arg,
            yaml_param_file_arg,
            antenna_offset_gps1_arg,
            mag_declination_arg,
            record_images_arg,
            click_filepath_arg,
            pps,
            radalt,
            spectrometer,
            inertial_sense_node,
            delayed_cam0,
            delayed_cam1,
      #      delayed_panel_scan,
      #      delayed_auto_cal,
            delayed_sync,
            delayed_record
        ]
    )
