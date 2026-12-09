# Built on Fedora Copr. The version comes from pyproject.toml (see .copr/Makefile);
# the fallback below is only used for a manual rpmbuild.
%global fallback_version 1.1.0

Name:           verity
Version:        %{?pkg_version}%{!?pkg_version:%{fallback_version}}
Release:        1%{?dist}
Summary:        Secure, verified CD ripper (Test & Copy, AccurateRip, FLAC/WAV)

License:        MIT
URL:            https://github.com/anotherwildo/verity
Source0:        %{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  desktop-file-utils
BuildRequires:  python3dist(pytest)
BuildRequires:  flac

Requires:       cdparanoia
Requires:       cdrdao
Requires:       flac
Recommends:     python3-discid

%description
Verity rips audio CDs the way Exact Audio Copy does on Windows: every track is
read with error correction, read again to prove the result is repeatable,
checked against the AccurateRip database, tagged from MusicBrainz and saved as
FLAC and/or WAV with a full extraction log, cue sheet and gap detection.

%prep
%autosetup -n %{name}-%{version}

%generate_buildrequires
%pyproject_buildrequires

%build
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files -L verity
desktop-file-install --dir=%{buildroot}%{_datadir}/applications \
    packaging/io.github.verity.Verity.desktop

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/io.github.verity.Verity.desktop
%pyproject_check_import -e verity.gui
%pytest -v tests

%files -f %{pyproject_files}
%license LICENSE
%doc README.md
%{_bindir}/verity
%{_datadir}/applications/io.github.verity.Verity.desktop

%changelog
* Tue Dec 08 2026 anotherwildo - 1.1.0-1
- First RPM package, built on Fedora Copr
