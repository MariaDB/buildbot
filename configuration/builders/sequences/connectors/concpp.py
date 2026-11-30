import os
from pathlib import PurePath

import configuration.steps.commands.trigger as trigger
from configuration.builders.infra.runtime import (
    BuildSequence,
    DockerConfig,
    InContainer,
)
from configuration.steps.base import StepOptions
from configuration.steps.commands.base import URL, BashCommand, PowerShellCommand
from configuration.steps.commands.compile import MAKE, CompileCMakeCommand
from configuration.steps.commands.configure import ConfigureMariaDBCMake
from configuration.steps.commands.download import FetchTarball, GitInitFromCommit
from configuration.steps.commands.packages import (
    ArchiveSource,
    InstallDEBPackages,
    InstallRPMPackages,
    SavePackages,
    SetupDEBRepo,
    SetupRPMRepo,
)
from configuration.steps.commands.srpm import (
    SRPMCompare,
    SRPMInstallBuildDeps,
    SRPMRebuild,
)
from configuration.steps.commands.upload import FileUpload
from configuration.steps.commands.util import ConCSeries, PrintEnvironmentDetails
from configuration.steps.generators.cmake.generator import CMakeGenerator
from configuration.steps.generators.cmake.options import (
    BUILDPLATFORM,
    BUILDTOOLS,
    CMAKE,
    OTHER,
    WITH,
    BuildType,
    CMakeOption,
)
from configuration.steps.remote import PropFromShellStep, ShellStep
from git_auth import git_auth_args, git_auth_env_vars


def git_clone_step(step_wrapping_fn=lambda step: step, source_path: str = "."):
    source_path = PurePath(source_path)
    return step_wrapping_fn(
        ShellStep(
            command=GitInitFromCommit(
                repo_url="%(prop:repository)s",
                commit="%(prop:revision)s",
                workdir=source_path,
            ),
            secret_env_vars=git_auth_env_vars(),
            options=StepOptions(
                description="Initialize git repository",
                descriptionDone="Git repository initialized",
            ),
        ),
    )


def git_clone_sq(config: DockerConfig = None, source_path: str = "."):
    sequence = BuildSequence()
    if config:
        sequence.add_step(
            git_clone_step(
                lambda step: InContainer(
                    step,
                    docker_environment=config,
                ),
                source_path=source_path,
            )
        )
        return sequence
    sequence.add_step(git_clone_step(source_path=source_path))
    return sequence


def tarball(config: DockerConfig):
    ### INIT
    sequence = BuildSequence()

    ### ADD STEPS
    sequence.add_step(ShellStep(command=PrintEnvironmentDetails()))
    sequence.add_step(
        git_clone_step(lambda step: InContainer(step, docker_environment=config))
    )
    sequence.add_step(
        InContainer(
            ShellStep(
                command=ArchiveSource(
                    input_dir=PurePath("."),
                    output_dir=PurePath("ci_source"),
                    tarball_name="ci.tar.gz",
                ),
                options=StepOptions(
                    description="Archive source code",
                    descriptionDone="Source code archived",
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=ConfigureMariaDBCMake(
                    name="Create source package",
                    cmake_generator=CMakeGenerator(
                        use_ccache=False,
                        flags=[
                            CMakeOption(OTHER.GIT_BUILD_SRCPKG, True),
                            CMakeOption(WITH.OPENSSL, False),
                            CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
                        ],
                    ),
                ),
                options=StepOptions(
                    description="Create source package - Configure CMake",
                    descriptionDone="Create source package - CMake configured",
                ),
            ),
            docker_environment=config,
        ),
    )

    # C/C series (major.minor) of the libmariadb submodule, e.g. 3.4
    sequence.add_step(
        InContainer(
            PropFromShellStep(
                command=ConCSeries(),
                property="conc_series",
            ),
            docker_environment=config,
        ),
    )
    sequence.add_step(
        InContainer(
            ShellStep(
                command=SavePackages(
                    packages=[
                        "ci_source/ci.tar.gz",
                        "*src.tar.gz",
                    ],
                    destination="/packages/%(prop:buildnumber)s",
                    generate_sha256=True,
                ),
                url=URL(
                    url=f"{os.environ['ARTIFACTS_URL']}/connector-cpp/%(prop:buildnumber)s",
                    url_text="Source tarball",
                ),
                options=StepOptions(
                    description="Save source packages",
                    descriptionDone="Source packages saved",
                ),
            ),
            docker_environment=config,
        )
    )

    sequence.add_step(trigger.ConCPP())

    return sequence


def mariadb_repo(config: DockerConfig, conc_repos: dict[str, str]):
    """
    Sets the mariadb_repo property: the MariaDB Server version whose repo on
    mirror.mariadb.org has the build's C/C series (conc_series), as listed
    in conc_repos.
    """
    cases = "\n".join(
        f"        {series}) echo {repo} ;;" for series, repo in conc_repos.items()
    )
    sequence = BuildSequence()
    sequence.add_step(
        InContainer(
            PropFromShellStep(
                command=BashCommand(
                    name="mariadb_repo",
                    cmd=f"""
    case "%(prop:conc_series)s" in
{cases}
    esac
    """,
                ),
                property="mariadb_repo",
            ),
            docker_environment=config,
        )
    )
    return sequence


def deb(
    config: DockerConfig,
    jobs: int,
    package_platform_suffix: str,
    source_path: str,
    deb_path: str,
    do_step_if=lambda props: True,
):
    ### INIT
    sequence = BuildSequence()

    sequence.add_step(
        InContainer(
            ShellStep(
                command=SetupDEBRepo(
                    repo_name="mariadb",
                    repo_url="https://mirror.mariadb.org/repo/%(prop:mariadb_repo)s",
                ),
                options=StepOptions(
                    description="DEB - Setup MariaDB repository",
                    descriptionDone="DEB - MariaDB repository setup done",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    # During the deb packaging steps, we need to have recent development files of
    # the MariaDB client library available in the container,
    # as the C/C++ build needs to link to the system level library, hence installing from
    # the MariaDB repository instead of using the older version from Debian repos
    sequence.add_step(
        InContainer(
            ShellStep(
                command=InstallDEBPackages(
                    packages=["libmariadb-dev"],
                ),
                options=StepOptions(
                    description="DEB - Install MariaDB development packages",
                    descriptionDone="DEB - MariaDB development packages installed",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=ConfigureMariaDBCMake(
                    name="DEB",
                    cmake_generator=CMakeGenerator(
                        source_path=source_path,
                        builddir=deb_path,
                        use_ccache=True,
                        flags=[
                            CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
                            CMakeOption(
                                OTHER.PACKAGE_PLATFORM_SUFFIX, package_platform_suffix
                            ),
                            CMakeOption(OTHER.DEB, True),
                            CMakeOption(OTHER.CPACK_GENERATOR, "DEB"),
                            CMakeOption(OTHER.MARIADB_LINK_DYNAMIC, True),
                            CMakeOption(OTHER.USE_SYSTEM_INSTALLED_LIB, True),
                        ],
                    ),
                ),
                options=StepOptions(
                    description="DEB - Configure CMake",
                    descriptionDone="DEB - CMake configured",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=CompileCMakeCommand(
                    workdir=PurePath(deb_path),
                    target=MAKE.PACKAGE,
                    jobs=jobs,
                ),
                options=StepOptions(
                    description="DEB - Build package",
                    descriptionDone="DEB - Package built",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
        ),
    )

    return sequence


def rpm(
    config: DockerConfig,
    jobs: int,
    package_platform_suffix: str,
    source_path: str,
    rpm_path: str,
    os_name: str,
):
    ### INIT
    sequence = BuildSequence()

    sequence.add_step(
        InContainer(
            ShellStep(
                command=SetupRPMRepo(
                    repo_name="mariadb",
                    repo_url="https://mirror.mariadb.org/yum/%(prop:mariadb_repo)s",
                    name=f"{os_name}:Setup MariaDB repository",
                ),
                options=StepOptions(
                    description=f"{os_name}:Setup MariaDB repository",
                    descriptionDone=f"{os_name}:MariaDB repository setup done",
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    # the same motivation as in the deb sequence, we need the recent
    # development files of the MariaDB client library, hence installing MariaDB-devel
    # from the MariaDB repository
    sequence.add_step(
        InContainer(
            ShellStep(
                command=InstallRPMPackages(
                    packages=["MariaDB-devel"],
                ),
                options=StepOptions(
                    description=f"{os_name}:Install MariaDB development packages",
                    descriptionDone=f"{os_name}:MariaDB development packages installed",
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=ConfigureMariaDBCMake(
                    name="RPM",
                    cmake_generator=CMakeGenerator(
                        source_path=source_path,
                        builddir=rpm_path,
                        use_ccache=True,
                        flags=[
                            CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
                            CMakeOption(
                                OTHER.PACKAGE_PLATFORM_SUFFIX, package_platform_suffix
                            ),
                            CMakeOption(OTHER.RPM, True),
                            CMakeOption(OTHER.CPACK_GENERATOR, "RPM"),
                            CMakeOption(OTHER.MARIADB_LINK_DYNAMIC, True),
                            CMakeOption(OTHER.USE_SYSTEM_INSTALLED_LIB, True),
                        ],
                    ),
                ),
                options=StepOptions(
                    description="RPM - Configure CMake",
                    descriptionDone="RPM - CMake configured",
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=CompileCMakeCommand(
                    workdir=PurePath(rpm_path),
                    target=MAKE.PACKAGE_SOURCE,
                    jobs=jobs,
                ),
                options=StepOptions(
                    description="RPM - Build source package",
                    descriptionDone="RPM - Source package built",
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=CompileCMakeCommand(
                    workdir=PurePath(rpm_path),
                    target=MAKE.PACKAGE,
                    jobs=jobs,
                ),
                options=StepOptions(
                    description="RPM - Build package",
                    descriptionDone="RPM - Package built",
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name="Move RPM packages",
                    workdir=PurePath(rpm_path),
                    cmd=f"mkdir -p srpms rpms && mv ./*.src.rpm srpms/ && cp ./*.rpm rpms/",
                ),
                options=StepOptions(
                    description="RPM - Move packages",
                    descriptionDone="RPM - Packages moved",
                ),
            ),
            docker_environment=config,
        ),
    )

    return sequence


def deb_pkg_tests(config: DockerConfig, deb_path: str, do_step_if=lambda props: True):
    """
    This sequence should take a clean Docker environment as an input to ensure
    that all dependencies required by the .deb are correctly specified,
    and then run the C/C++ tests.
    """
    ### INIT
    sequence = BuildSequence()

    sequence.add_step(
        InContainer(
            ShellStep(
                command=SetupDEBRepo(
                    repo_name="mariadb",
                    repo_url="https://mirror.mariadb.org/repo/%(prop:mariadb_repo)s",
                ),
                options=StepOptions(
                    description="DEB - Setup MariaDB repository",
                    descriptionDone="DEB - MariaDB repository setup done",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    # Testing that .deb can be installed and all dependencies are correctly specified,
    # by installing in a clean environment and running the C/C++ tests
    sequence.add_step(
        InContainer(
            ShellStep(
                command=InstallDEBPackages(
                    packages=["./*.deb"],
                    workdir=PurePath(deb_path),
                ),
                options=StepOptions(
                    description="DEB - Install .deb packages",
                    descriptionDone="DEB - .deb packages installed",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name="Test DEB - C/C++ Tests",
                    workdir=PurePath(f"{deb_path}/test"),
                    cmd="export TEST_HOST=$SIDECAR_HOST && ./cjportedtests",
                    user="root",
                ),
                env_vars=[
                    ("TEST_UID", "root"),
                    ("TEST_PASSWORD", ""),
                    ("TEST_PORT", "3306"),
                    ("TEST_SCHEMA", "test"),
                    ("TEST_VERBOSE", "true"),
                ],
                options=StepOptions(
                    description="DEB - Run C/C++ tests",
                    descriptionDone="DEB - C/C++ tests done",
                    doStepIf=do_step_if,
                ),
            ),
            docker_environment=config,
        ),
    )
    return sequence


def rpm_pkg_tests(config: DockerConfig, rpm_path: str, os_name: str):
    """
    This sequence should take a clean Docker environment as an input to ensure
    that all dependencies required by the .rpm are correctly specified,
    and then run the C/C++ tests.
    """
    ### INIT
    sequence = BuildSequence()

    sequence.add_step(
        InContainer(
            ShellStep(
                command=SetupRPMRepo(
                    repo_name="mariadb",
                    repo_url="https://mirror.mariadb.org/yum/%(prop:mariadb_repo)s",
                    name=f"{os_name}:Setup MariaDB repository",
                ),
                options=StepOptions(
                    description=f"{os_name}:Setup MariaDB repository",
                    descriptionDone=f"{os_name}:MariaDB repository setup done",
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    # Testing that .rpm can be installed and all dependencies are correctly
    # specified, by installing in a clean environment and running the C/C++ tests
    sequence.add_step(
        InContainer(
            ShellStep(
                command=InstallRPMPackages(
                    packages=["./*.rpm"],
                    workdir=PurePath(rpm_path),
                    name=f"{os_name}:Install .rpm pkg",
                ),
                options=StepOptions(
                    description=f"{os_name}:Install .rpm packages",
                    descriptionDone=f"{os_name}:.rpm packages installed",
                ),
            ),
            docker_environment=config,
            container_commit=True,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name=f"{os_name}:Test C/C++ Tests",
                    workdir=PurePath(f"{rpm_path}/test"),
                    cmd="export TEST_HOST=$SIDECAR_HOST && ./cjportedtests",
                    user="root",
                ),
                env_vars=[
                    ("TEST_UID", "root"),
                    ("TEST_PASSWORD", ""),
                    ("TEST_PORT", "3306"),
                    ("TEST_SCHEMA", "test"),
                    ("TEST_VERBOSE", "true"),
                ],
                options=StepOptions(
                    description=f"{os_name}:Run C/C++ tests",
                    descriptionDone=f"{os_name}:C/C++ tests done",
                ),
            ),
            docker_environment=config,
        ),
    )
    return sequence


def srpm_pkg_test(config: DockerConfig, jobs, rpms_dir: str):
    sequence = BuildSequence()

    sequence.add_step(
        InContainer(
            docker_environment=config,
            container_commit=True,
            step=ShellStep(
                command=SRPMInstallBuildDeps(
                    workdir=PurePath(rpms_dir),
                ),
                options=StepOptions(
                    description="SRPM - Installing build dependencies",
                    descriptionDone="SRPM - Build dependencies installed",
                ),
            ),
        )
    )

    sequence.add_step(
        InContainer(
            docker_environment=config,
            step=ShellStep(
                command=SRPMRebuild(
                    jobs=jobs,
                    workdir=PurePath(rpms_dir),
                ),
                options=StepOptions(
                    description="SRPM - Rebuild",
                    descriptionDone="SRPM - Rebuild done",
                ),
            ),
        )
    )

    sequence.add_step(
        InContainer(
            docker_environment=config,
            step=ShellStep(
                command=SRPMCompare(
                    workdir=PurePath(rpms_dir),
                    ci_rpms_dir="rpms",
                    rebuilt_rpms_dir="../../rpmbuild/RPMS",
                ),
                options=StepOptions(
                    description="SRPM - Compare",
                    descriptionDone="SRPM - Compare done",
                ),
                warn_on_fail=True,
            ),
        )
    )

    return sequence


def get_source_package(config: DockerConfig, source_path: str):
    sequence = BuildSequence()
    sequence.add_step(ShellStep(command=PrintEnvironmentDetails()))
    sequence.add_step(
        InContainer(
            ShellStep(
                command=FetchTarball(workdir=PurePath(source_path)),
                options=StepOptions(
                    description="Fetch tarball",
                    descriptionDone="Fetch tarball done",
                ),
            ),
            docker_environment=config,
        )
    )
    return sequence


def bintar(
    config: DockerConfig,
    jobs: int,
    package_platform_suffix: str,
    bintar_path: str,
    source_path: str,
    with_asan_ubsan=False,
    with_msan=False,
):
    sequence = BuildSequence()
    env_vars = None
    flags = [
        CMakeOption(OTHER.CONC_WITH_UNIT_TESTS, False),
        CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
        CMakeOption(OTHER.PACKAGE_PLATFORM_SUFFIX, package_platform_suffix),
    ]

    if with_msan:
        flags.append(CMakeOption(WITH.MSAN, True))
        flags.append(
            CMakeOption(
                CMAKE.EXE_LINKER_FLAGS, "-L${MSAN_LIBDIR} -Wl,-rpath,${MSAN_LIBDIR}"
            )
        )
        flags.append(
            CMakeOption(
                CMAKE.SHARED_LINKER_FLAGS, "-L${MSAN_LIBDIR} -Wl,-rpath,${MSAN_LIBDIR}"
            )
        )
        flags.append(
            CMakeOption(
                CMAKE.MODULE_LINKER_FLAGS, "-L${MSAN_LIBDIR} -Wl,-rpath,${MSAN_LIBDIR}"
            )
        )

    if with_asan_ubsan:
        sequence.add_step(
            InContainer(
                ShellStep(
                    command=BashCommand(
                        name="Checkout latest C/C",
                        cmd=f"git {git_auth_args()} fetch origin %(prop:conc_series)s && git reset --hard FETCH_HEAD",
                        workdir=PurePath(source_path) / "libmariadb",
                    ),
                    secret_env_vars=git_auth_env_vars(),
                    options=StepOptions(
                        description="Checking out latest C/C",
                        descriptionDone="Checked out latest C/C",
                    ),
                ),
                docker_environment=config,
            )
        )
        flags.append(CMakeOption(WITH.ASAN, True))
        flags.append(CMakeOption(WITH.UBSAN, True))
        env_vars = [
            (
                "ASAN_OPTIONS",
                "detect_stack_use_after_return=1:detect_leaks=1:abort_on_error=1:atexit=0:detect_invalid_pointer_pairs=3:dump_instruction_bytes=1:allocator_may_return_null=1",
            ),
            (
                "UBSAN_OPTIONS",
                f"suppressions=/home/buildbot/{source_path}/UBSAN.supp:print_stacktrace=1:report_error_type=1:halt_on_error=1",
            ),
        ]

    sequence.add_step(
        InContainer(
            ShellStep(
                command=ConfigureMariaDBCMake(
                    name="Bintar",
                    cmake_generator=CMakeGenerator(
                        source_path=source_path,
                        builddir=bintar_path,
                        use_ccache=True,
                        flags=flags,
                    ),
                ),
                env_vars=env_vars,
                options=StepOptions(
                    description="Bintar - Configure CMake",
                    descriptionDone="Bintar - CMake configured",
                ),
            ),
            docker_environment=config,
        ),
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=CompileCMakeCommand(
                    workdir=PurePath(bintar_path),
                    target=MAKE.PACKAGE,
                    jobs=jobs,
                ),
                env_vars=env_vars,
                options=StepOptions(
                    description="Bintar - Compile",
                    descriptionDone="Bintar - Compile done",
                ),
            ),
            docker_environment=config,
        ),
    )

    # For the bintar test, we use libmariadb previously built from the source tree
    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name="Test bintar - C/C++ ctest",
                    workdir=PurePath(f"{bintar_path}/test"),
                    cmd="export TEST_HOST=$SIDECAR_HOST && ctest --output-on-failure",
                ),
                env_vars=[
                    ("TEST_UID", "root"),
                    ("TEST_PASSWORD", ""),
                    ("TEST_PORT", "3306"),
                    ("TEST_SCHEMA", "test"),
                    ("TEST_VERBOSE", "true"),
                ]
                + (env_vars if env_vars else []),
                options=StepOptions(
                    description="Bintar - Run C/C++ ctest",
                    descriptionDone="Bintar - C/C++ ctest done",
                ),
            ),
            docker_environment=config,
        ),
    )
    return sequence


def save_packages(config: DockerConfig, packages: list[str], user: str = "buildbot"):
    sequence = BuildSequence()
    sequence.add_step(
        InContainer(
            ShellStep(
                command=SavePackages(
                    packages=packages,
                    destination="/packages/%(prop:tarbuildnum)s/%(prop:buildername)s",
                    user=user,
                    generate_sha256=True,
                ),
                options=StepOptions(
                    description="Save packages",
                    descriptionDone="Save packages done",
                ),
                url=URL(
                    url=f"{os.environ['ARTIFACTS_URL']}/connector-cpp/%(prop:tarbuildnum)s/%(prop:buildername)s",
                    url_text="Packages",
                ),
            ),
            docker_environment=config,
        )
    )
    return sequence


def windows(jobs: int, target_platform: str):
    sequence = BuildSequence()
    sequence.add_step(git_clone_step())

    if target_platform == "32-bit":
        cmake_generator = CMakeGenerator(
            build_platform=BUILDPLATFORM.WIN32,
            build_tool=BUILDTOOLS.WINVS2022,
            flags=[],
        )
    if target_platform == "64-bit":
        cmake_generator = CMakeGenerator(build_tool=BUILDTOOLS.WINVS2022, flags=[])

    cmake_generator.flags.extend(
        [
            CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
            CMakeOption(WITH.SSL, "SCHANNEL"),
            CMakeOption(OTHER.CONC_WITH_UNIT_TESTS, False),
            CMakeOption(OTHER.CONC_WITH_MSI, False),
            CMakeOption(OTHER.INSTALL_PLUGINDIR, "plugin"),
        ],
    )

    sequence.add_step(
        ShellStep(
            command=ConfigureMariaDBCMake(
                name="RelWithDebugInfo",
                cmake_generator=cmake_generator,
            ),
            options=StepOptions(
                description="Configure CMake",
                descriptionDone="CMake configured",
            ),
        ),
    )

    sequence.add_step(
        ShellStep(
            command=CompileCMakeCommand(
                jobs=jobs,
                config=BuildType.RELWITHDEBUG,
            ),
            options=StepOptions(
                description="Build package",
                descriptionDone="Package built",
            ),
        ),
    )

    sequence.add_step(
        ShellStep(
            command=BashCommand(
                name="C/C++ ctest",
                cmd="cd test && ctest --output-on-failure",
            ),
            env_vars=[
                ("TEST_UID", "root"),
                ("TEST_PASSWORD", "test"),
                ("TEST_PORT", "3306"),
                ("TEST_SCHEMA", "test"),
            ],
            options=StepOptions(
                description="Run C/C++ ctest",
                descriptionDone="C/C++ ctest done",
            ),
        ),
    )

    sequence.add_step(
        PropFromShellStep(
            command=BashCommand(
                name="find MSI",
                cmd="find . -maxdepth 1 -type f -name '*.msi' -exec basename {} \\;",
                workdir=PurePath("wininstall"),
            ),
            property="packages",
        ),
    )

    sequence.add_step(
        ShellStep(
            command=BashCommand(
                name="MSI sha256sums",
                cmd='sha256sum "%(prop:packages)s" > sha256sums.txt',
                workdir=PurePath("wininstall"),
            ),
            options=StepOptions(
                description="Write MSI sha256sums",
                descriptionDone="MSI sha256sums written",
            ),
        ),
    )

    sequence.add_step(
        FileUpload(
            workersrc="wininstall\\%(prop:packages)s",
            masterdest="/srv/buildbot/connectors/cpp/%(prop:tarbuildnum)s/%(prop:buildername)s/%(prop:packages)s",
            mode=0o755,
            url=f"{os.environ['ARTIFACTS_URL']}/connector-cpp/%(prop:tarbuildnum)s/%(prop:buildername)s/",
        )
    )

    sequence.add_step(
        FileUpload(
            workersrc="wininstall\\sha256sums.txt",
            masterdest="/srv/buildbot/connectors/cpp/%(prop:tarbuildnum)s/%(prop:buildername)s/sha256sums.txt",
            mode=0o755,
            url=f"{os.environ['ARTIFACTS_URL']}/connector-cpp/%(prop:tarbuildnum)s/%(prop:buildername)s/sha256sums.txt",
        )
    )
    return sequence


def _has_abi_base(step):
    return bool(step.getProperty("abi_base"))


def abi(config: DockerConfig, jobs: int, old_path: str, new_path: str):
    """
    Builds the latest release of the pushed commit's series, swaps in the
    library built from the pushed commit, and runs the release's tests
    against it. Skipped when the series has no release yet, that release is
    not GA (MACPP_VERSION_QUALITY), or the pushed commit's version is not
    ahead of that release.
    """
    sequence = BuildSequence()
    old_source = f"{old_path}/source"
    old_build = f"{old_path}/build"
    new_source = f"{new_path}/source"
    new_build = f"{new_path}/build"
    flags = [
        CMakeOption(OTHER.CONC_WITH_UNIT_TESTS, False),
        CMakeOption(CMAKE.BUILD_TYPE, BuildType.RELWITHDEBUG),
    ]

    sequence.add_step(ShellStep(command=PrintEnvironmentDetails()))
    sequence.add_step(
        git_clone_step(
            lambda step: InContainer(step, docker_environment=config),
            source_path=new_source,
        )
    )

    # MACPP_VERSION "1.01.0007" -> 1.1.7; release tags are versions (1.1.9), with an
    # optional -rN suffix (1.1.9-r1) for a release plus extra tests.
    # Prints nothing when there is no GA release to compare with.
    sequence.add_step(
        InContainer(
            PropFromShellStep(
                command=BashCommand(
                    name="last release",
                    cmd=rf"""
    raw="$(sed -n 's/^SET(MACPP_VERSION "\([0-9.]*\)").*/\1/p' CMakeLists.txt)"
    if [[ -z "${{raw}}" ]]; then
      echo "MACPP_VERSION not found in CMakeLists.txt" >&2
      exit 1
    fi
    IFS=. read -r major minor patch <<< "${{raw}}"
    series="$((10#${{major}})).$((10#${{minor}}))"
    version="${{series}}.$((10#${{patch}}))"
    base="$(git {git_auth_args()} ls-remote --tags --refs origin \
      | sed 's#.*refs/tags/##' \
      | grep -E "^${{series//./\\.}}\.[0-9]+(-r[0-9]+)?$" \
      | sort -V \
      | tail -n 1)"
    if [[ -z "${{base}}" ]]; then
      echo "Pushed commit: ${{version}}, no ${{series}} release" >&2
      exit 0
    fi
    [[ "${{base}}" =~ ^([0-9]+\.[0-9]+\.[0-9]+) ]]
    base_version="${{BASH_REMATCH[1]}}"
    echo "Pushed commit: ${{version}}, last ${{series}} release: ${{base}} (${{base_version}})" >&2
    newest="$(sort -V <<< "${{base_version}}"$'\n'"${{version}}" | tail -n 1)"
    if [[ "${{base_version}}" == "${{version}}" || "${{newest}}" != "${{version}}" ]]; then
      exit 0
    fi
    git {git_auth_args()} fetch --depth 1 origin tag "${{base}}" >&2
    quality="$(git show "${{base}}:CMakeLists.txt" \
      | sed -n 's/^SET(MACPP_VERSION_QUALITY "\([a-zA-Z]*\)").*/\1/p')"
    echo "Release ${{base}} quality: ${{quality:-ga}}" >&2
    if [[ -z "${{quality}}" || "${{quality,,}}" == "ga" ]]; then
      echo "${{base}}"
    fi
    """,
                    workdir=PurePath(new_source),
                ),
                property="abi_base",
                secret_env_vars=git_auth_env_vars(),
            ),
            docker_environment=config,
        )
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=GitInitFromCommit(
                    repo_url="%(prop:repository)s",
                    commit="%(prop:abi_base)s",
                    workdir=PurePath(old_source),
                ),
                secret_env_vars=git_auth_env_vars(),
                options=StepOptions(
                    description="Initialize git repository - last release",
                    descriptionDone="Git repository initialized - last release",
                    doStepIf=_has_abi_base,
                ),
            ),
            docker_environment=config,
        )
    )

    for name, source_path, build_path in [
        ("Last release", old_source, old_build),
        ("Pushed commit", new_source, new_build),
    ]:
        sequence.add_step(
            InContainer(
                ShellStep(
                    command=ConfigureMariaDBCMake(
                        name=name,
                        cmake_generator=CMakeGenerator(
                            source_path=source_path,
                            builddir=build_path,
                            use_ccache=True,
                            flags=flags,
                        ),
                    ),
                    options=StepOptions(
                        description=f"{name} - Configure CMake",
                        descriptionDone=f"{name} - CMake configured",
                        doStepIf=_has_abi_base,
                    ),
                ),
                docker_environment=config,
            )
        )
        sequence.add_step(
            InContainer(
                ShellStep(
                    command=CompileCMakeCommand(
                        workdir=PurePath(build_path),
                        jobs=jobs,
                    ),
                    options=StepOptions(
                        description=f"{name} - Compile",
                        descriptionDone=f"{name} - Compile done",
                        doStepIf=_has_abi_base,
                    ),
                ),
                docker_environment=config,
            )
        )

    # Overwrites the release's library file, so its tests load the new one
    # whatever their RPATH/RUNPATH says.
    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name="Swap library",
                    cmd=f"""
    new_lib="$(find {new_build} -maxdepth 1 -name 'libmariadbcpp.so*' -type f -print -quit)"
    old_lib="$(find {old_build} -maxdepth 1 -name 'libmariadbcpp.so*' -type f -print -quit)"
    if [[ -z "${{new_lib}}" || -z "${{old_lib}}" ]]; then
      echo "libmariadbcpp.so not found in both builds" >&2
      exit 1
    fi
    if ! ldd {old_build}/test/* 2>/dev/null | grep -q libmariadbcpp; then
      echo "The release's tests do not load libmariadbcpp.so" >&2
      exit 1
    fi
    cp -v "${{new_lib}}" "${{old_lib}}"
    """,
                ),
                options=StepOptions(
                    description="Swap in the pushed commit's library",
                    descriptionDone="Pushed commit's library swapped in",
                    doStepIf=_has_abi_base,
                ),
            ),
            docker_environment=config,
        )
    )

    sequence.add_step(
        InContainer(
            ShellStep(
                command=BashCommand(
                    name="Last release ctest",
                    workdir=PurePath(f"{old_build}/test"),
                    cmd="export TEST_HOST=$SIDECAR_HOST && ctest --output-on-failure",
                ),
                env_vars=[
                    ("TEST_UID", "root"),
                    ("TEST_PASSWORD", ""),
                    ("TEST_PORT", "3306"),
                    ("TEST_SCHEMA", "test"),
                    ("TEST_VERBOSE", "true"),
                ],
                options=StepOptions(
                    description="Run last release's ctest on the new library",
                    descriptionDone="Last release's ctest on the new library done",
                    doStepIf=_has_abi_base,
                ),
            ),
            docker_environment=config,
        )
    )
    return sequence
